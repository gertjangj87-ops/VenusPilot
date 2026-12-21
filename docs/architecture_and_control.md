# VenusPilot: Architecture & Control Reference

> **Language / Taal:** **English** · [Nederlands](nl/architecture_and_control.md) · [Overview](../README.md) · [Installation & Configuration](installation_and_configuration.md)

VenusPilot is a local strategic controller for the Marstek Venus E 3.0 home battery. Its premise is simple: fill the battery with surplus solar power or cheap grid electricity, and discharge that energy only when grid electricity is most expensive. For marginal spreads of a few cents, the battery stays idle to avoid unnecessary cycle wear.

> [!NOTE]
> **Geographic focus — Netherlands:** VenusPilot is developed specifically for the **Netherlands** (Dutch 2027 post-net-metering tariffs, Dutch EPEX SPOT via EnergyZero, DSMR P1 smart meters, and flat kWh-based grid tariffs without peak demand charges). In other countries — where tax/VAT rules, export tariffs, capacity charges (e.g., Belgian *capaciteitstarief*), fixed feed-in regimes (e.g., German EEG), bidding-zone prices, or plug-in power regulations differ — **costs, savings, and optimal dispatch behavior may differ substantially**.

## Executive Summary

Control runs at two distinct speeds. Every second, net grid power from the smart meter is read and exposed as a virtual meter so the battery balances household fluctuations and passing clouds in roughly one second. Every 15 minutes, the strategic planner looks up to 36 hours ahead using real quarter-hour EPEX prices (including tomorrow's prices once published around 13:05 CET) and a local solar irradiance forecast.

Planning uses deterministic Linear Programming (SciPy HiGHS) rather than black-box AI. Every quarter-hour accounts for real conversion losses, battery wear (`€ 0.02/kWh` discharged), an extra arbitrage margin on grid charging and grid export (`€ 0.01/kWh`), and separate buy and export prices (including negative prices). The controller selects one of five modes per quarter: `CHARGE` (grid charging), `DISCHARGE` (self-consumption), `EXPORT` (active Force Discharge grid trading on rare lucrative peaks), `HOLD` (preserve charge while still absorbing unexpected solar surplus), or `EV_PAUSE` (block discharging while an EV is charging). Small price ripples around the cutoff are filtered out to prevent restless switching.

Over the past seven completed days (exponentially recency-weighted with a 5-day half-life), VenusPilot continuously calibrates `P25`/`P50`/`P75` household load across five daily blocks (`night`, `morning`, `afternoon`, `evening_peak`, and `late_evening`), using Tukey's trimean (`0.25·P25 + 0.50·P50 + 0.25·P75`) in the LP and `P75` for Pass 2 PV unmasking. One evening dining out or a single heavy laundry day (≤ 21% weight) cannot hijack the profile, while sustained afternoon air-conditioning during a heatwave adapts the plan within 2–3 days. In parallel, it calibrates real PV yield against the weather forecast (`pv_factor`) and real round-trip efficiency (`measured_rte`).

Everything runs locally on your LAN. Whenever grid charging starts, VenusPilot writes a stop target (`42011 TARGET_SOC`) directly to the inverter so charging stops safely even if the server crashes. Every write is confirmed via read-back, protected by a drift circuit breaker, and every 7–14 days the battery performs a 100% LFP cell balance.

The sections below document the full technical chain: from the 1-second DSMR stream via `p1-bridge` and AstraMeter, to the 15-minute Linear Program, Modbus TCP (`:502`) register sequences, safety watchdogs, SQLite calibration, and failure handling.

---

## 1. Three-Layer Architecture

System stability comes from cleanly separating fast zero-export regulation (~1 s) from strategic energy planning (15 min):

```mermaid
flowchart TD
    Dongle["Homey Energy Dongle (DSMR 5.0 WebSocket)"] -->|"1 Hz raw DSMR chunks"| Bridge["p1-bridge (Docker, 0.0.0.0:8081)"]
    Bridge -->|"GET 127.0.0.1:8081/api/p1 (stale: 503 or 0W)"| Astra["AstraMeter (Docker, network_mode: host)"]
    Astra -->|"UDP virtual Marstek CT002 (~0.6-1.0 s)"| Marstek["Marstek Venus E 3.0 (LAN UTP, V144+)"]

    Bridge -->|"GET http://p1-bridge:8081/api/p1 (30s poll + kWh counter delta)"| VP["VenusPilot (Docker :8080 + SQLite WAL)"]
    EZ["EnergyZero Public v1 (96 quarter prices/day)"] -->|"EPEX 15m (hourly + >13:05 CET)"| VP
    OM["Open-Meteo (minutely_15 GTI, -15m aligned)"] -->|"PV forecast 15m (hourly)"| VP
    VP <-->|"Modbus TCP :502 (Unit ID 1, single socket + Lock)"| Marstek

    Homey["Homey Pro / Self-Hosted (Local API Bearer)"] -->|"POST /api/ev & /api/override (X-API-Key header)"| VP
    Homey -->|"GET Insights 7d (03:10, URL-encoded) + optional live PV / EV poll"| VP
    VP -->|"PUT 7 AVD capabilities (60s + on mode change)"| Homey
    VP -->|"GET /webhook?event=...&tag=... (30m cooldown)"| Homey
    Homey -.->|"Dashboard iframe /schedule (local LAN / Tailscale)"| VP
```

### Why the Protocols Do Not Interfere

| Layer | Component | Cadence | Protocol | Responsibility |
| :--- | :--- | :--- | :--- | :--- |
| Operational (fast) | `p1-bridge` + `astrameter` | `1 Hz` / `~0.6–1.0 s` | WebSocket → HTTP JSON → UDP | Translates net P1 grid power into a virtual CT002 meter. The Marstek operates in native *Self-Consumption* and regulates to 0 W itself. |
| Strategic & safety | `venuspilot` | `30 s` poll / `15 min` plan | Modbus TCP (`:502`) | Decides per quarter whether the Marstek should discharge (`DISCHARGE`), trade to the grid (`EXPORT`), hold (`HOLD`), pause for EV (`EV_PAUSE`), or grid-charge (`CHARGE`), verified by read-back and watchdogs. Quarter-average `grid_avg_w` comes primarily from cumulative DSMR kWh counter deltas (with 30s samples as fallback). |
| Presentation & events | `Homey` | `60 s` + event-driven | Homey Local REST API | Displays 7 key metrics and Insights, sends push alerts, and notifies VenusPilot immediately when EV charging starts or stops. |

- **Process isolation & shared image:** `p1-bridge` builds the shared `venuspilot:local` Docker image (`docker compose build p1-bridge`) and runs as its own container (`command: ["python", "-m", "venuspilot.p1_bridge"]`). `venuspilot` reuses the exact same image so SciPy is built only once and restarting or updating `venuspilot` never interrupts AstraMeter's 1-second loop.
- **Networking, Docker & container hardening:** `astrameter` runs with `network_mode: host` (required for Marstek UDP broadcast discovery), `command: ["astrameter", "-c", "/config/config.ini"]`, and `DASHBOARD_ALLOW_WRITE = False`. `p1-bridge` listens on `0.0.0.0:8081`, publishes only `127.0.0.1:8081:8081` on the host for `astrameter`, and is reachable by `venuspilot` internally at `http://p1-bridge:8081/api/p1`. All three services enforce Docker log rotation (`max-size: 10m`, `max-file: 5`). Both `p1-bridge` and `venuspilot` include a Docker `healthcheck` on `/health` (complemented by an internal `SIGTERM` watchdog). The `Dockerfile` installs OS `tzdata` (ensuring `TZ=Europe/Amsterdam` works in both `ZoneInfo` and C-level log timestamps), installs all transitive packages from `requirements.lock` with strict SHA-256 verification (`pip install --require-hashes --no-deps`), and runs as non-root user `venuspilot` with write permissions restricted to `/data` and `/app/config` (`/app/src` remains read-only).

---

## 2. Layer 1: The 1-Second Loop (`p1_bridge.py` & AstraMeter)

The Homey Energy Dongle (with Local API enabled) exposes a local WebSocket (`ws://<dongle-ip>/ws`) streaming raw DSMR telegrams at ~1 Hz.

### 2.1 Stream Framing & CRC16-IBM Verification

WebSocket frames can split telegrams at arbitrary byte boundaries. `DsmrStreamBuffer` in [p1_bridge.py](../src/venuspilot/p1_bridge.py) processes incoming chunks in five steps:

1. Incoming chunks are buffered directly as raw `bytearray` bytes (no premature `decode(..., errors="ignore")`), with `max_size = 65536` on `websockets.connect`.
2. Complete telegrams are extracted from `b"/"` through `b"!"` plus 4 hex bytes.
3. **Fragmented corrupt checksums:** if at least 4 bytes follow `b"!"` and are NOT valid hex (e.g., `b"!A1BG"` without `\r\n`), the buffer never truncates at `bang + 1`; it slices to the next `\n` or to `bang + 5` so the corrupted checksum bytes are passed into `verify_dsmr_crc()` and rejected cleanly.
4. Only after extracting valid frames is the buffer bounded to `32 KiB`: at most a bounded tail starting from a subsequent `b"/"` at index `> 0` is kept, and garbage without `b"!"` is dropped completely to prevent OOM growth.
5. Any frame containing a non-ASCII byte (`>= 0x80`) is rejected BEFORE CRC16 computation so wire bit-flips cannot silently vanish. `verify_dsmr_crc()` then checks the 4-char hex suffix against CRC16-IBM (`poly = 0xA001`, init `0x0000`) over raw bytes `b"/" .. b"!"`. Empty checksums (DSMR 2.2) are rejected by default (`allow_empty_crc=False`, strictly opt-in). Decoding as ASCII happens only after validation passes; failed frames increment `crc_errors` or `non_ascii_errors`.

### 2.2 Net Total Power & Cumulative kWh Counters

Smart 3-phase meters publish both per-phase values (`21.7.0`, `41.7.0`, `61.7.0`) and the meter-netted total registers. `parse_dsmr_telegram()` uses only the total registers:

```math
P_{\text{net}} = \big(\text{OBIS } \texttt{1-0:1.7.0} - \text{OBIS } \texttt{1-0:2.7.0}\big) \times 1000\text{ W}
```

- Positive (`+`): net import from the grid (household demand).
- Negative (`-`): net export to the grid (solar surplus).
- Telegrams with $`\vert{}P_{\text{net}}\vert{} > 30\,000\text{ W}`$ (configurable via `max_plausible_power_w`, roughly 3×25 A plus headroom) or missing total registers are rejected; per-phase values are never summed as a fallback.
- Cumulative kWh registers (`1.8.1`, `1.8.2`, `2.8.1`, `2.8.2`) are parsed and exposed via `/api/p1`. At quarter-hour rollover, `venuspilot` computes exact `grid_avg_w` primarily from the counter delta over monotonic elapsed time ($`\Delta t_s`$, immune to NTP clock jumps):

  ```math
  \Delta E_{\text{net}} = (1.8.1 + 1.8.2 - 2.8.1 - 2.8.2)_{\text{end}} - (1.8.1 + 1.8.2 - 2.8.1 - 2.8.2)_{\text{start}}, \quad P_{\text{grid,avg}} = \Delta E_{\text{net}} \cdot \frac{3\,600\,000}{\Delta t_s}\text{ W}
  ```

  The counter delta is accepted only when $`720\text{ s} \le \Delta t_s \le 960\text{ s}`$, the closing timestamp lies within `±90 s` of `slot_start + 15 min`, and $`\vert{}\Delta E_{\text{net}}\vert{} \le 10\text{ kWh}`$. Otherwise `QuarterAccumulator` falls back to the 30-second sample mean.

### 2.3 Staleness, Reconnects & Logging

- **Monotonic age (`age_s`):** `BridgeState` tracks the age of the last telegram via `time.monotonic()`, so a backward NTP step cannot make stale P1 data look fresh to AstraMeter.
- **Receive timeout:** if no frame arrives for `max(30 s, 2 × stale_after_s)` (for example a half-open TCP socket after a dongle reboot), the WebSocket closes and reconnects with exponential backoff (`1 s → 2 s → 4 s → 8 s → 16 s → max 30 s`).
- **Low log noise:** Uvicorn runs in `p1-bridge` with `access_log=False`, preventing 86,400 daily `GET /api/p1` lines in Docker logs while keeping `STALE` transitions, recoveries, reconnects, and CRC errors logged.
- **Stale behavior (`> 15 s`), configurable via `P1_STALE_HTTP_MODE`:**
  - `503` (default): `GET /api/p1` returns HTTP `503 Service Unavailable` so AstraMeter stops feeding stale watts to the inverter. Verify this in Shadow Mode by unplugging the dongle briefly and checking AstraMeter (`:52500`) and the Marstek.
  - `zero` (fallback): if AstraMeter holds onto its last reading on HTTP `503`, set `P1_STALE_HTTP_MODE=zero` in `.env` so `/api/p1` returns HTTP `200` with `{"power_w": 0.0, "stale": true}`.
  - VenusPilot itself always polls with `?allow_stale=true` so it detects staleness immediately and dispatches a Homey alert after `60 s`.

---

## 3. Layer 2: External Data, 2027 Tariffs & 36-Hour LP Planner

### 3.1 External Data Sources (`fetcher.py`)

| Source | Endpoint & Parameters | Resolution | Validation, Alignment & Fallback |
| :--- | :--- | :--- | :--- |
| EPEX quarter-hour prices | `https://public.api.energyzero.nl/public/v1/prices` (`energyType=ENERGY_TYPE_ELECTRICITY`, `interval=INTERVAL_QUARTER`) | 96 quarters/day (bare EPEX `base`) | Validates every entry with `math.isfinite()` (skipping individual `null`/`NaN`/`Inf` items rather than dropping the entire feed). Retains all 96 slots of today (`include_past_today=True`), caches every fresh fetch in SQLite (`cached_price_slots_json`), and stores the latest complete day as a `v_end` fallback. On boot, `_restore_forecast_caches()` filters from local today `00:00` and splits at `current_q`: past slots go through `_dedup_finite_reference_slots()` and active slots (`>= current_q`) go through `_normalize_contiguous_slots(..., max_quarters=200)` so an earlier morning gap never truncates evening or tomorrow prices. Logs quarter counts per local day and warns if unequal to `96` (`92`/`100` on DST days). Falls back to the legacy hourly endpoint (4×15m expansion) on outage. |
| Open-Meteo PV | `https://api.open-meteo.com/v1/forecast` (`minutely_15=global_tilted_irradiance`, `timezone=UTC`, `forecast_days=3`) | 15 min in UTC (`-15 min` aligned) | Open-Meteo `global_tilted_irradiance` represents the average over the preceding 15 minutes (`12:00Z` = `11:45Z–12:00Z`), whereas EPEX slots are start-labeled (`11:45Z`). `_align_open_meteo_quarter_start()` shifts each timestamp by `-15 min`, coerces `null`/`NaN`/`Inf` to `0.0`, and caches fresh fetches in SQLite (`cached_pv_forecast_json`). Raw forecast: $`P_{\text{pv,raw}}(t) = \sum_s \text{GTI}_s(t) \cdot \text{kWp}_s`$. Open-Meteo azimuth convention: `0 = South`, `-90 = East`, `+90 = West`. |
| Homey Insights & live polls | `GET /api/manager/insights/log/<quote(uri)>/<quote(id)>/entry?resolution=last7Days` and `GET /api/manager/devices/device/<quote(dev_id)>` | 1 hour (7d) or live poll | Runs daily at `03:10` local (plus on cold start). All device IDs, capability IDs, and Insights URIs in `fetcher.py`, `homey.py`, and `cli.py` are percent-encoded via `urllib.parse.quote(..., safe="")`. Supports ISO-8601 strings and integer epoch-milliseconds, warns if `unit != "W"`, checks live PV/EV values with `math.isfinite()`, and backfills via `INSERT OR IGNORE` and `UPDATE ... WHERE IS NULL`. |

### 3.2 2027 Dynamic Tariff Formula (No Net Metering)

With Dutch net metering (*saldering*) ending in 2027, VenusPilot models separate buy and export tariffs. All constants are configurable in `config.yaml`:

```math
p_{\text{buy}}(t) = (1 + \text{VAT}) \cdot p_{\text{spot}}(t) + c_{\text{markup}} + c_{\text{tax}} = 1.21 \cdot p_{\text{spot}}(t) + 0.1265
```

```math
p_{\text{sell}}(t) = p_{\text{spot}}(t) + c_{\text{bonus}} = p_{\text{spot}}(t) + 0.0200
```

- `0.0200` (purchasing markup) and `0.1065` (energy tax) already include 21% VAT, so the `1.21` multiplier applies only to bare EPEX spot prices. *(Verify your Dutch utility's final 2027 energy tax and markup in early January 2027.)*
- $`p_{\text{sell}}`$ has NO `max(0, ...)` clamp. Whenever bare EPEX drops below `-€ 0.02/kWh` (e.g., `-€ 0.10/kWh` → $`p_{\text{sell}} = -€\ 0.08/\text{kWh}`$), the LP sees that exporting incurs a fee and prioritizes absorbing solar surplus.
- **Netherlands-specific tariff structure:** This two-price kWh formula assumes no net metering and no peak capacity/demand tariff. Countries with different tax structures, time-of-use network fees, peak capacity charges, or non-NL EPEX bidding zones will require adapting both `config.yaml` and potentially the LP objective or price fetcher.

### 3.3 Battery Capacity Model (No Double-Counted DoD)

[config.py](../src/venuspilot/config.py) separates nameplate and usable capacity explicitly:

- `nominal_capacity_kwh = 5.12`: datasheet cell capacity.
- `usable_capacity_kwh = 4.70`: real AC-dischargeable capacity at `800 W` across `[min_soc_pct = 12%, max_soc_pct = 100%]`.

The LP state $`e_t`$ is expressed directly in AC-dischargeable kWh ($`e_t \in [0;\; 4.70]`$):

```math
e_{\text{usable}}(\text{SoC}) = \text{clip}\!\left(\frac{\text{SoC} - 12}{100 - 12},\; 0,\; 1\right) \cdot 4.70
```

```math
e_{t+1} = e_t + \text{RTE} \cdot (c_{\text{grid}, t} + c_{\text{pv}, t}) - (d_{\text{house}, t} + d_{\text{export}, t})
```

Because charging is multiplied by `measured_rte` and total discharging $`d_{\text{house}, t} + d_{\text{export}, t}`$ subtracts 1-to-1 from `0..4.70 kWh`, neither the 88% DoD nor $`\sqrt{\text{RTE}}`$ ever shrinks usable capacity twice.

### 3.4 LP Formulation (`planner.py`, SciPy HiGHS)

Every quarter at `:00/:15/:30/:45 + 3s` (and immediately on EV events), `build_plan()` builds a sparse Linear Program over all available quarters $`t \in \{0, \dots, N-1\}`$ ($`N \le 144`$, up to 36 hours). Solve time is roughly 2–5 ms.

**Forecasted energy per quarter ($`\Delta t = 0.25\text{ h}`$):**
- Household demand per daily block (local time `Europe/Amsterdam`): $`L_t = \text{load\_profile\_w}[\text{block}(t)] \cdot 0.25 / 1000`$, where `load_profile_w` is the recency-weighted Tukey trimean (`0.25·P25 + 0.50·P50 + 0.25·P75`) of the five configurable blocks (`night` 00–07, `morning` 07–12, `afternoon` 12–17, `evening_peak` 17–21, `late_evening` 21–24), falling back to `base_load_w` if unset. Pass 2 PV unmasking additionally reads each block's `P75` upper quantile (`load_profile_quantiles`).
- PV yield: $`S_t = (P_{\text{pv,raw}}(t) \cdot \text{pv\_factor}) \cdot 0.25 / 1000`$
- Net household demand: $`\text{net\_load}_t = \max(0,\; L_t - S_t)`$
- PV surplus: $`\text{pv\_surplus}_t = \max(0,\; S_t - L_t)`$

**Five decision variables per quarter $`t`$ (plus optional slack $`s \ge 0`$ during `balancing_soft`):**
1. $`c_{\text{grid}, t} \in [0,\; P_{\text{chg,max}} \cdot 0.25]`$: AC energy charged from the grid (kWh).
2. $`c_{\text{pv}, t} \in [0,\; \min(P_{\text{chg,max}} \cdot 0.25,\; \text{pv\_surplus}_t)]`$: AC energy charged from own solar surplus (kWh).
3. $`d_{\text{house}, t} \in [0,\; \min(P_{\text{dis,max}} \cdot 0.25,\; \text{net\_load}_t)]`$: AC energy discharged to cover household demand, valued at $`p_{\text{buy}, t}`$ (kWh).
4. $`d_{\text{export}, t} \in [0,\; P_{\text{dis,max}} \cdot 0.25]`$ (or `0` when `allow_grid_export_arbitrage = false`): AC energy actively exported to the grid via Force Discharge, valued at $`p_{\text{sell}, t}`$ (kWh).
5. $`e_{t+1} \in [0,\; E_{\text{usable}}]`$: AC-dischargeable stored energy at the end of quarter $`t`$ (kWh).

**Constraints:**
- Energy balance: $`e_{t+1} - e_t - \text{RTE}\cdot c_{\text{grid}, t} - \text{RTE}\cdot c_{\text{pv}, t} + d_{\text{house}, t} + d_{\text{export}, t} = 0`$, with $`e_0 = e_{\text{usable}}(\text{SoC}_{\text{now}})`$.
- Combined charge power limit: $`c_{\text{grid}, t} + c_{\text{pv}, t} \le P_{\text{chg,max}} \cdot 0.25`$.
- Combined discharge power limit: $`d_{\text{house}, t} + d_{\text{export}, t} \le P_{\text{dis,max}} \cdot 0.25`$.
- Simultaneous charge/discharge guard (`d_house = 0` / `d_export = 0`): at extreme negative buy prices (within the EPEX floor of `-€ 0.50/kWh`), simultaneously charging $`1/\text{RTE}`$ and discharging $`1`$ becomes mathematically profitable once:

  ```math
  \text{RTE} < 1 \quad \text{and} \quad \frac{p_{\text{buy}, t} + m_{\text{arb}} + \varepsilon}{\text{RTE}} + (c_{\text{deg}} - p_{\text{buy}, t} + \varepsilon) \le 0
  ```

  With defaults (`c_deg = 0.02`, `m_arb = 0.01`, `RTE = 0.80`), this occurs at $`p_{\text{buy}, t} \le -€\ 0.139/\text{kWh}`$ (with an analogous check for $`d_{\text{export}, t}`$ against $`p_{\text{sell}, t}`$). For those slots, the LP sets the discharge upper bound to `0` so $`c_{\text{grid}}`$, $`e_{t+1}`$, and `42011 TARGET_SOC` remain physically pure.

**Objective function (minimize electricity bill plus battery wear):**
Substituting $`g_{\text{imp}, t} = \text{net\_load}_t - d_{\text{house}, t} + c_{\text{grid}, t}`$ and $`g_{\text{exp}, t} = \text{pv\_surplus}_t - c_{\text{pv}, t} + d_{\text{export}, t}`$ and dropping constants yields an always-bounded LP even at `-€ 0.50/kWh`:

```math
\min \sum_{t=0}^{N-1} \Big( (p_{\text{buy}, t} + m_{\text{arb}} + \varepsilon)\, c_{\text{grid}, t} + (p_{\text{sell}, t} + \varepsilon)\, c_{\text{pv}, t} + (c_{\text{deg}} - p_{\text{buy}, t} + \varepsilon)\, d_{\text{house}, t} + (c_{\text{deg}} + m_{\text{arb}} - p_{\text{sell}, t} + \varepsilon)\, d_{\text{export}, t} \Big) - v_{\text{end}} \cdot e_N + 10.0 \cdot s
```

Default parameters:
- $`c_{\text{deg}} = €\ 0.02/\text{kWh}`$: battery degradation cost, charged strictly per discharged kWh ($`d_{\text{house}, t} + d_{\text{export}, t}`$). Chosen because an LFP battery at ~200–300 cycles/yr is calendar-age limited rather than cycle-wear limited.
- $`m_{\text{arb}} = €\ 0.01/\text{kWh}`$ (`min_arbitrage_margin_eur`): safety margin applied to grid charging (`c_grid`, AC-in) and active grid export (`d_export`, AC-out). At `RTE = 0.80`, grid arbitrage carries a total buffer of `€ 0.02 + € 0.01 / 0.80 = € 0.0325/kWh` above pure RTE compensation (absorbing ±2% RTE estimation error), while `EXPORT` carries `€ 0.03/kWh`. Free PV self-consumption (`c_pv` → `d_house`) carries only $`c_{\text{deg}} = €\ 0.02/\text{kWh}`$.
- $`\varepsilon = €\ 0.001/\text{kWh}`$ (`tie_breaker`): prevents arbitrary energy shuffling on identical prices.
- $`v_{\text{end}}`$: conservative terminal energy value anchored on the last complete local calendar day ($`\ge 92`$ quarters) in the horizon. If no day in the horizon has at least 92 quarters, VenusPilot falls back to the cached complete day in SQLite (`last_full_day_buy_prices`), and only then to the available slice (with a `WARNING`):

  ```math
  p_{\text{floor}} = c_{\text{markup}} + c_{\text{tax}} = 0.1265 \quad (p_{\text{spot}} = 0)
  ```

  ```math
  v_{\text{end}} = \max\!\left(0,\; \min\!\left(\max(\bar{p}_{\text{buy,last day}},\; p_{\text{floor}}) - c_{\text{deg}},\; \frac{\max(P_{10,\text{last day}},\; p_{\text{floor}}) + m_{\text{arb}}}{\text{RTE}}\right)\right)
  ```

  Using `max(avg_last_day, p_floor)` keeps $`v_{\text{end}}`$ positive even on negative storm days (`€ 0.1065/kWh`), while the upper cap prevents end-of-horizon phantom grid charging on normal prices without a proven peak afterward.
- Continuity, validation & solver fallback: `build_plan()` validates finiteness on SoC, `measured_rte` ($`[0.5;\; 1.0]`$), `pv_factor`, and load profile. `_normalize_contiguous_slots()` snaps timestamps within `±5 s` to exact quarter boundaries (dropping skewed timestamps with a warning), deduplicates and drops non-finite prices, forward-fills 1–2 quarter gaps (without merging charge blocks across gaps), and truncates before any gap of `>= 3` quarters. If `linprog` still fails, `scheduler.py` falls back safely to `DISCHARGE` and sends a Homey alert.

**Break-even thresholds at `RTE = 0.80` (`c_deg = 0.02`, `m_arb = 0.01`):**
- Grid charging for house offset pays off when the later peak buy price satisfies:

  ```math
  p_{\text{peak}} > \frac{p_{\text{buy}} + 0.01}{0.80} + 0.02 \quad (\text{e.g., buy at } €\,0.20 \implies \text{peak} > €\,0.283)
  ```

- PV storage for house offset pays off once the later buy price satisfies:

  ```math
  p_{\text{peak}} > \frac{p_{\text{sell}}}{0.80} + 0.02 \quad (\text{e.g., export at } €\,0.10 \implies \text{peak} > €\,0.145)
  ```

- Active grid export (`EXPORT`, `d_export`) only triggers after higher-value house demand is covered, when export revenue exceeds charge/opportunity cost plus wear and margin:

  ```math
  p_{\text{sell,peak}} > \frac{p_{\text{buy,low}} + 0.01}{0.80} + 0.03 \quad \text{(from grid)} \qquad \text{or} \qquad p_{\text{sell,peak}} > \frac{p_{\text{sell,low}}}{0.80} + 0.03 \quad \text{(from surplus PV)}
  ```

### 3.5 Horizon Before & After ~13:05 CET

- **Before ~13:05 CET (`tomorrow_available = False`):** tomorrow's EPEX prices are not yet published. VenusPilot never copies today as a fake estimate; it plans over the remaining quarters of today while keeping $`v_{\text{end}}`$ and peak detection anchored on all 96 quarters of today so thresholds never drift intraday.
- **After ~13:05 CET (`tomorrow_available = True`):** as soon as EnergyZero publishes tomorrow's 96 quarters, the horizon jumps from ~44 to ~140 quarters. [scheduler.py](../src/venuspilot/scheduler.py) logs a single compact `HORIZON-JUMP SNAPSHOT` comparing `BEFORE` and `AFTER` (including `v_end`, mode counts, and the first 8 planned slots with reasons).

### 3.6 Multi-Pass Mapping from LP Output to 5 Modes

The continuous LP solution ($`c_{\text{grid}, t}`$, $`c_{\text{pv}, t}`$, $`d_{\text{house}, t}`$, $`d_{\text{export}, t}`$, $`e_{t+1}`$) is mapped to discrete modes and Modbus targets in four passes:

1. **Pass 1 — Base classification (`mode_threshold_kwh = 0.025 kWh` = `100 W` avg over 15 min) & balancing:**
   - **Soft balance (`balancing_soft`, days 7–13):** if the horizon is too short to reach 100%, full-day price peaks are added to `blocked_grid_charge_slots`. Once `SoC >= 99%` during `balancing_soft` (without PV surplus `> 100 W` and off-peak), Pass 1 holds `CHARGE` across consecutive quarters until `BalanceMonitor` completes the 10-minute CV taper.
   - **Hard balance (`balancing_hard`, day 14+):** on $`t = 0`$, Pass 1 picks `HOLD` if $`t`$ is a price peak or `max_charge_w == 0`, otherwise `CHARGE` at `max_charge_w`. If the constrained hard-balance LP raises a solver error (`hard_balance_lp_failed`), Pass 1 directly forces `HOLD` on peaks (or when `max_charge_w == 0`) and `CHARGE` on non-peak slots through `hard_balance_end_idx`, so the battery never reverts to `DISCHARGE` from the base LP.
   - **Normal classification:**
     - $`c_{\text{grid}, t} \ge 0.025\text{ kWh}`$ → **`CHARGE`** (target power rounded to `50 W` steps, never exceeding `max_charge_w`).
     - $`d_{\text{export}, t} \ge 0.025\text{ kWh}`$ → **`EXPORT`** (target discharge power `(d_house + d_export) * 4000 W` rounded to `50 W` steps, never exceeding `max_discharge_w`).
     - $`d_{\text{house}, t} + d_{\text{export}, t} \ge 0.025\text{ kWh}`$ → **`DISCHARGE`**.
     - Otherwise → **`HOLD`**.
   - **EV protection (`ev_block_grid_charging`):** when `ev_charging == True` at $`t = 0`$, any non-`CHARGE` mode (including `DISCHARGE` and `EXPORT`) becomes **`EV_PAUSE`** (`"EV charging — discharging paused"`). With the default `ev_block_grid_charging: false`, the battery may still grid-charge (`CHARGE`) during cheap overnight EV sessions. On a single-phase connection or shared circuit without dynamic load-balancing, set `ev_block_grid_charging: true` so `CHARGE` on $`t = 0`$ also switches to **`EV_PAUSE`** (`"EV charging — charging and discharging paused"`).
   - **Anti-fragmentation (`min_charge_block_quarters = 2`):** isolated 1-quarter `CHARGE` spikes caused by quarter-hour price noise are suppressed to `HOLD` (or `EV_PAUSE`) and recorded in `suppressed_charge_slots` so Pass 2 and Pass 2.5 cannot flip them to `DISCHARGE`. Suppression is deliberately skipped when:
     - continuing an active `CHARGE` block (`prev_mode == CHARGE` at $`t = 0`$, restored from SQLite `active_mode` on boot),
     - `balancing_hard`, an active `balancing_soft` taper on $`t = 0`$, or a 1-quarter `balancing_soft` top-up that genuinely brings the battery to `>= max_soc_pct - 2%`,
     - a negative spot price ($`p_{\text{buy}} < p_{\text{floor}}`$).
     Charge blocks are never merged across forward-filled EPEX gaps.
2. **Pass 2 — Unmasking PV-masked & P75 busy-hour quarters:**
   - When expected solar covers most of the central Tukey trimean demand $`L_t`$ (`net_load < 100 W`, e.g., `PV = 600 W` at 18:00 with `450 W` block load), OR when real demand can plausibly exceed solar up to the block's calibrated **`P75` upper quantile** (`p75_w > pv_pred_w`), Pass 1 leaves $`d_{\text{house}, t} < 0.025\text{ kWh}`$ and picks `HOLD` even if buy prices are high and sudden cooking or appliance demand spikes.
   - Because the Marstek in `DISCHARGE` (*Self-Consumption* with AstraMeter) still absorbs solar surplus automatically, Pass 2 computes `min_discharge_price` for every such `HOLD` slot (with `SoC > min_soc + 0.5%`, not in `suppressed_charge_slots`, not `EV_PAUSE`, and not a hard-balance peak pause): the lowest `price_buy_eur` of any planned `DISCHARGE` slot before the next `CHARGE` block or empty battery (or $`v_{\text{end}} + c_{\text{deg}}`$ if none exists).
   - Whenever $`p_{\text{buy}, t} \ge \text{min\_discharge\_price}`$ or (`SoC >= 95%` and $`p_{\text{buy}, t} > p_{\text{sell}, t} / \text{RTE} + c_{\text{deg}}`$), Pass 2 flips the slot to **`DISCHARGE`** (`"Self-consumption — PV charging + standby for peak demand"` on PV surplus, or `"Self-consumption — covering peak demand with solar"` on small net deficit).
3. **Pass 2.5 — Slot-0 cutoff hysteresis (`mode_hysteresis_eur = 0.015`):**
   - Prevents small price ripples around the economic boundary from chattering register `44003` between `HOLD` and `DISCHARGE`.
   - Collects `dis_prices` and `hold_prices` over the next 12 hours strictly before the next `CHARGE` block or empty battery (`expected_soc <= min_soc + 0.5%`), excluding `pv_unmasked_slots`, slots with `c_pv >= 0.025 kWh`, `suppressed_charge_slots`, `EXPORT`, and `EV_PAUSE`.
   - If either list is empty or `max(hold_prices) >= min(dis_prices)` (inverted boundary), hysteresis is skipped. Otherwise `cutoff = 0.5 * (min(dis_prices) + max(hold_prices))` and `prev_mode` is retained while $`\vert{}p_{\text{buy}, 0} - \text{cutoff}\vert{} < 0.015`$. Hysteresis never overrides `EV_PAUSE`, `CHARGE`, `EXPORT`, `suppressed_charge_slots`, `balancing_hard`, or `min_soc`.
4. **Pass 3 — Crash-safety `target_soc_pct` (`42011`) & human-readable reasons:**
   - For every `CHARGE` slot, the planned end SoC of the contiguous `CHARGE` block is computed and written to Modbus register `42011`.
   - Register `42011` is set to `max_soc_pct` (`100%`) only when `balancing_hard` is active, when a `balancing_soft` taper is running on $`t = 0`$, or when that specific `CHARGE` block itself finishes at `>= max_soc_pct - 2%`. A separate overnight arbitrage block during `balancing_soft` (when solar fills the battery to 100% the next afternoon) keeps `42011` bounded to `ceil(expected_soc_block_end)` so a container crash never overcharges from the grid.

### 3.7 State Machine of the 5 Modes

```mermaid
stateDiagram-v2
    [*] --> HOLD : Startup / Preserve charge
    HOLD --> CHARGE : Cheap grid charge or 100% balance (off-peak)
    HOLD --> DISCHARGE : Expensive quarter or PV/P75 unmasking at peak
    HOLD --> EXPORT : Rare lucrative export spike (Force Discharge)
    DISCHARGE --> HOLD : Cheaper block, min SoC, or hard-balance peak pause
    DISCHARGE --> EXPORT : Export spike exceeds house demand
    EXPORT --> DISCHARGE : Export spike ends, house peak continues
    EXPORT --> HOLD : Peak ends or min SoC reached
    CHARGE --> HOLD : Block finished, target SoC reached, or balance peak pause
    CHARGE --> DISCHARGE : Direct transition into expensive peak

    DISCHARGE --> EV_PAUSE : POST /api/ev charging=true (<1 s)
    EXPORT --> EV_PAUSE : POST /api/ev charging=true (<1 s)
    HOLD --> EV_PAUSE : POST /api/ev charging=true (<1 s)
    CHARGE --> EV_PAUSE : charging=true with ev_block_grid_charging=true
    EV_PAUSE --> DISCHARGE : charging=false (+45 s debounce) or 12 h timeout -> expensive quarter
    EV_PAUSE --> HOLD : charging=false (+45 s debounce) or 12 h timeout -> hold
    EV_PAUSE --> CHARGE : Cheap grid-charge block (when ev_block_grid_charging=false)
```

---

## 4. Layer 3: Marstek Modbus TCP (`:502`) & Safety Watchdogs

All Marstek communication runs over a single TCP socket on port `502` (Unit ID `1`) in [modbus.py](../src/venuspilot/modbus.py), serialized with an `asyncio.Lock`:

- **Client settings (`pymodbus==3.16.3`):** strictly uses `device_id=` (verified by a signature contract test against `AsyncModbusTcpClient`), `timeout=2.0 s`, `retries=0`, and `reconnect_delay=0`. Setting `reconnect_delay=0` prevents silent background reconnects without reapplying TCP keepalives and clearing the register cache.
- **TCP keepalives & socket cleanup:** immediately after every `connect()`, the driver sets `SO_KEEPALIVE=1`, `TCP_KEEPIDLE=30` (`TCP_KEEPALIVE` on macOS), `TCP_KEEPINTVL=10`, and `TCP_KEEPCNT=3`. Consecutive requests pause by `inter_request_delay_ms = 50 ms`. Both `poll()` and `apply_mode()` close the client immediately on any error or timeout so the single-client Marstek never gets wedged on a zombie socket.
- **Plausibility guards:** polls with `abs(ac_power_w) > 5000` (e.g., sentinel `0x8000_0000`) or battery voltage outside `[0, 100] V` are rejected immediately and count toward `check_outage()` so a wedged inverter still triggers an alert. During read-back, `apply_mode()` also verifies `0 <= soc_raw <= 100`; out-of-range readings (such as `0xFFFF = 65535`) fall back to `soc_filter.last_valid_soc` or fail read-back directly so corrupt registers can never falsely trigger `target_reached=True`.

### 4.1 Hardware Requirements & Register Map (Marstek Venus E 3.0)

> [!IMPORTANT]
> - **Wired Ethernet & firmware:** Modbus TCP on the Marstek Venus E 3.0 requires a wired UTP connection and firmware V144+.
> - **Firmware freeze:** upgrade once to a stable V144+ release and avoid blind updates afterward; Marstek occasionally changes register layouts across firmware updates. Optionally block the battery from internet access in your router after setup.
> - **32-bit byte/word order:** standard Modbus big-endian bytes, big-endian words (MSW-first): `(reg[0] << 16) | reg[1]`.
> - **Cell temperature (`35010`):** intentionally not polled; under 800 W operation in a normal indoor environment, cell temperature stays around ~30 °C.

#### Read Registers (polled every 30 s)

| Address | Type | Scale | Unit | Description |
| :--- | :--- | :--- | :--- | :--- |
| `32100` | `uint16` | `× 0.01` | `V` | Battery voltage |
| `32101` | `int16` | `× 0.01` | `A` | Battery current (`+` charging / `-` discharging) |
| `32102–32103` | `int32` | `× 1` | `W` | Battery DC power |
| `32104` | `uint16` | `× 1` | `%` | Raw State of Charge (passed through `SocGlitchFilter`) |
| `32200` | `uint16` | `× 0.1` | `V` | AC grid voltage |
| `32202–32203` | `int32` | `× 1` | `W` | Inverter AC power (`+` charging / `-` discharging; invertible via `ac_power_invert_sign`) |
| `33000–33001` | `uint32` | `× 0.01` | `kWh` | Cumulative total charged energy *(verify `0.01` vs `0.1` scale and AC-vs-DC live with `probe-modbus`)* |
| `33002–33003` | `uint32` | `× 0.01` | `kWh` | Cumulative total discharged energy *(verify live with `probe-modbus` alongside `32102` and `32202`)* |
| `35100` | `uint16` | `1` | code | Internal inverter state |

#### Write & Verification Registers

| Address | Values | Function |
| :--- | :--- | :--- |
| `42000` | `21930` (`0x55AA`) = ON, `21947` (`0x55BB`) = OFF | RS-485 / external Force Mode switch |
| `42010` | `0` = Stop, `1` = Force Charge, `2` = Force Discharge | Force Mode command |
| `42011` | `12..100` (`%`) | Target SoC crash safety net during `CHARGE` |
| `42020` | `0..max_charge_w` (`50 W` steps, never above limit) | Force Charge power setpoint |
| `42021` | `0..max_discharge_w` (`50 W` steps, never above limit) | Force Discharge power setpoint (`EXPORT`) |
| `43000` | `0` = Manual, `1` = Self-Consumption (Anti-feed), `2` = Trade | Native Marstek work mode |
| `44002` | `0..max_charge_w` (`50 W` steps) | Max charge power in *Self-Consumption* |
| `44003` | `0..max_discharge_w` (`0` blocks discharging) | Max discharge power in *Self-Consumption* |

### 4.2 Exact Write Sequences per Mode

All power setpoints are rounded via `BatteryConfig.round_power_w()` in `50 W` steps, capped so rounding never exceeds `max_charge_w` or `max_discharge_w`.

| Mode | Complete Register Sequence | Marstek + AstraMeter Behavior |
| :--- | :--- | :--- |
| **`DISCHARGE`** | 1. `42010 = 0` (Force stop first)<br>2. `42000 = 0x55BB` (RS-485 off)<br>3. `43000 = 1` (Self-Consumption)<br>4. `44002 = max_charge_w` (`800`)<br>5. `44003 = max_discharge_w` (`800`) | AstraMeter active: discharges up to `800 W` on household load and charges free up to `800 W` on PV surplus. |
| **`HOLD` / `EV_PAUSE`** *(default: `max_discharge_zero`)* | 1. `42010 = 0` (Force stop first)<br>2. `42000 = 0x55BB` (RS-485 off)<br>3. `43000 = 1` (Self-Consumption)<br>4. `44002 = max_charge_w` (`800`)<br>5. `44003 = 0` | AstraMeter active: does not discharge (`0 W`), while unexpected PV surplus is still stored automatically. |
| **`HOLD` / `EV_PAUSE`** *(fallback: `force_standby`)* | 1. `42000 = 0x55AA`<br>2. `42010 = 0` | Use only if `probe-modbus --test-neutral` shows your firmware ignores `44003 = 0`. In `force_standby`, unexpected PV surplus is not absorbed during `HOLD`. |
| **`CHARGE`** *(default: `enable_rs485_before_force_mode: true`)* | 1. `42020 = charge_w` (`50 W` step)<br>2. `42011 = target_soc` (crash safety)<br>3. `42000 = 0x55AA`<br>4. `42010 = 1` (Force Charge last) | Forced grid charging (PV joins automatically). Stops autonomously at `target_soc` even if VenusPilot crashes. *(Verify `42000`/`42010` order live via `probe-modbus --test-charge-order`.)* |
| **`EXPORT`** *(default: `enable_rs485_before_force_mode: true`)* | 1. `42021 = discharge_w` (`50 W` step)<br>2. `42000 = 0x55AA`<br>3. `42010 = 2` (Force Discharge last) | Forced AC discharge at `discharge_w` covering house load first and exporting surplus to the grid. Firmware stops autonomously (`42010 -> 0`) at `min_soc_pct`. Leaving `EXPORT` always writes `42010 = 0` before `42000 = 0x55BB`. |

### 4.3 Per-Register Write-on-Change, Read-Back & Drift Circuit Breaker

```mermaid
sequenceDiagram
    participant Sched as Scheduler (15m / EV)
    participant Drv as MarstekModbusDriver
    participant Bat as Marstek Venus E 3.0 (:502)
    participant Hom as Homey Alert

    Sched->>Drv: apply_mode(ModeCommand)
    alt All registers match last_verified_registers
        Drv-->>Sched: Skip write (per-register write-on-change)
    else DRY_RUN = true (Shadow Mode)
        Drv-->>Sched: Log [SHADOW MODE] changed registers + reason (0 writes)
    else Live Modbus write (max 3 attempts)
        Drv->>Bat: Lock + write only changed registers in fixed order
        Note over Drv: Wait readback_delay_s (3.0 s)
        Drv->>Bat: Lock + read 32104, 42000, 42010, 42011, 42020, 42021, 43000, 44002, 44003
        Bat-->>Drv: Actual register values + SoC
        alt Registers match (or CHARGE target / EXPORT min-SoC reached with 42010==0)
            Drv-->>Sched: Update last_verified_registers + reset drift/breaker -> OK
        else Mismatch
            Note over Drv: Clear last_verified_registers -> next attempt writes full sequence
            Drv-->>Sched: Fail after 3 attempts -> Homey alert (3x in a row: circuit breaker OPEN)
        end
    end
```

- **Cold-start seeding & per-register diff (`last_verified_registers`):** the first successful `poll()` populates `last_verified_registers` so `42010 = 0` is not needlessly written at boot if already `0`. After every successful read-back, the driver stores the verified values of `42000`, `42010`, `42011`, `42020`, `42021`, `43000`, `44002`, and `44003` (reading `42020..42021` in one 2-register packet). Switching between `DISCHARGE` and `HOLD` therefore writes ONLY register `44003`. `apply_mode()` skips writes only when every entry in `full_writes` exactly matches `last_verified_registers`.
- **30s drift detection & `_applying_mode` guard:** each `poll()` compares the 8 control registers against the last applied command, except while `_applying_mode` is true (during the `3.0 s` read-back delay). On external drift, the driver clears its cache and schedules recovery with exponential backoff (`30 s → 5 m → 15 m → 60 m`, measured via `time.monotonic()`).
- **EEPROM drift circuit breaker (`_last_attempted`):** if read-back fails 3 consecutive times for the same command, the circuit breaker opens and blocks recovery writes for 60 minutes (sending one `CRITICAL` Homey alert) to protect flash/EEPROM endurance. Because resets are keyed on `_last_attempted` (not `_last_applied`), re-issuing the same failing command 15 minutes later keeps the breaker open. Both breaker and backoff reset cleanly on: (a) a successful `apply_mode()` read-back, (b) a different `ModeCommand`, (c) a matching `poll()`, (d) `POST /api/override` or `force=True`, or (e) one automatic half-open probe after 60 minutes.
- **Target-SoC & min-SoC auto-reset awareness:** when the Marstek reaches `42011 TARGET_SOC` during `CHARGE` (or `>= 98%` when `target == 100%`), or reaches `min_soc_pct + 1%` during `EXPORT`, firmware resets `42010` to `0` automatically. Both read-back and drift detection treat this as normal completion.

### 4.4 BMS Glitch Filter & 100% LFP Cell Balancing

- **BMS glitch filter (`SocGlitchFilter`):** transient `0%` reads or single-poll jumps `> 15%` are ignored and held on the last valid SoC until 3 consecutive polls agree within `±2%`. The `is_settled` flag stays `False` until a valid non-zero reading is confirmed after startup, preventing a startup `0%` glitch from poisoning the RTE anchor.
- **Periodic 100% cell balancing (`BalanceMonitor`, strictly on `time.monotonic()`):**
  - **Days 7–13 (soft trigger):** if the normal 36-hour plan does not naturally reach `99.5%` SoC, the LP adds a soft target constraint with slack $`s \ge 0`$ ($`e_{t^*} + s \ge E_{\text{usable}} - 0.01`$, penalty $`10.0 \cdot s`$) so the LP remains feasible even on a short pre-13:05 horizon.
  - **Day 14+ (hard trigger):** forces `CHARGE` (`42011 = 100%`), automatically pausing in `HOLD` during price peaks (`price_buy >= P75` and `> daily mean + € 0.005`, computed over the full 96-quarter local day). The battery does not discharge, preserves its accumulated charge, and resumes `CHARGE` once the peak passes.
  - **Completion criteria (`BalanceMonitor.observe`):** the 10-minute taper timer (`SoC >= 99%` and `abs(AC) <= 50 W`) and cumulative 120-minute safety timeout (`SoC >= 98%`, persisted in SQLite `balance_high_soc_elapsed_s` every ≥ 60 s or on shutdown) advance ONLY in an active charging context:
    1. while in `CHARGE`, or
    2. while in `HOLD` or `DISCHARGE` with real PV surplus (`> 100 W`), or
    3. when firmware auto-reset `42010` to `0` during `CHARGE` at `SoC >= 98%`.
    During a `HOLD` peak pause or a brief dip to `97%`, cumulative 120m progress is preserved; it resets only after 3 consecutive polls `< 97%`. The 10m taper timer resets after 2 consecutive polls with `abs(AC) > 80 W` (the deadband `50–80 W` does not clear that streak).

---

## 5. Storage, Self-Calibration, Bounded Logging & Reporting (`storage.py`, `calibration.py`, `logging_utils.py`, `cli.py`, `regret.py`)

VenusPilot uses **SQLite in WAL mode** (`journal_mode=WAL`, `synchronous=NORMAL`, `busy_timeout=5000`, thread-safe via `RLock`, daily `PRAGMA wal_checkpoint(TRUNCATE)` at `03:15`) with exactly **4 bounded tables** and roughly 200–300 writes/day (`telemetry_15m` flushes only on quarter rollover and `stop()`, never every 30 s). Heavy SQLite calls inside async loops run via `asyncio.to_thread()`.

1. **`telemetry_15m`** (90-day retention, configurable via `storage.retention_days`): quarter-hour averages of P1 (`grid_avg_w` primarily from DSMR kWh counter deltas), actual PV and raw PV forecast (`NULL` when forecast is missing, never `0.0`), Marstek AC power, start/end SoC, cumulative kWh counters, EV flag, tariffs, and modes.
2. **`calibration_state`**: active calibration values (`load_profile_w` JSON, `load_profile_calibrated_blocks`, `base_load_w` = `night` block, `pv_factor`, `measured_rte`), RTE anchor (`rte_anchor_*`), balance state (`last_full_balance_at`, `balance_high_soc_elapsed_s`), restart recovery state (`active_mode`, `ev_charging`, `ev_charging_since`, `ev_release_at_utc`), daily markers (`last_insights_day`, `last_calibration_day`, `last_backup_day`), offline caches (`cached_price_slots_json`, `cached_pv_forecast_json`, `last_full_day_buy_prices`, `last_plan_json`), and operational daily counters (`daily_counters_json`). On load, `load_calibration()` validates every value with `math.isfinite()` and clamps to configured bounds; corrupt ISO timestamps are safely ignored by `_parse_iso()`.
3. **`daily_summary`**: one summary row per local calendar day containing `base_load_w` (`night`), `pv_factor`, `measured_rte`, `charged_kwh`, `discharged_kwh`, `savings_eur`, `pv_pred_kwh`, `pv_actual_kwh`, `pv_error_kwh`, `mode_switches`, `modbus_uptime_pct`, `balanced_full` (preserved across restarts via `last_full_balance_at`), and operational counters `modbus_writes`, `bms_glitches`, and `p1_stale_seconds`.
4. **`event_log`** (hard caps: **max 1,000 rows** and **max 30 days**, idempotently created on boot): bounded persistent event log storing `WARNING`/`ERROR`/`CRITICAL` entries plus selected `INFO` milestones (`engine_start`, `engine_stop`, `mode_change`, `ev_pause`, `ev_resume`, `manual_override`, `balance_complete`, `daily_calibration`, `daily_backup`). Identical `(component, level, message)` events within 5 minutes increment `count` and update `last_seen_utc` instead of adding new rows. Enforces caps both on write and during `03:15` maintenance.

### 5.1 The 3 Self-Calibrating Parameters

| Parameter | Default | Clamp | Schedule & Conditions | Exact Formula |
| :--- | :---: | :---: | :--- | :--- |
| **`load_profile_w`** *(5 daily blocks + `P25`/`P50`/`P75`; `base_load_w` = `night`)* | `400/450/450/600/450 W` | Per block (`[200, 700]` to `[200, 1500] W`; also clamped on load) | Daily at **`03:15`** over the last **7 completed local calendar days**; **≥ 60% valid quarters** per block-day (DST-exact) and **≥ 3 valid days**; recency half-life **`5.0 d`** | Reconstructs non-EV household load: $`P_{\text{house}} = P_{\text{grid}} + P_{\text{pv,actual}} - P_{\text{batt,ac}}`$ ($`\ge 50\text{ W}`$, NOT clipped to `800 W`; `batt_ac_avg_w IS NULL` skipped once Modbus exists, capped at $`\le 2500\text{ W}`$ on cold start). When both `pv_actual_w` and `pv_forecast_raw_w` are `NULL`, `0 W` PV is assumed only during `00:00–05:00` local (skipped fail-closed outside). Computes the arithmetic mean per `(day, block)`, weights each day by $`w_k = 0.5^{\text{age}_k / 5}`$ (yesterday ≈ 2.3× day 7; max single-day share 20.8% < 25%), computes weighted `P25`/`P50`/`P75` (stored in `load_profile_quantiles_json`), and sets `load_profile_w` to **Tukey's trimean** (`0.25·P25 + 0.50·P50 + 0.25·P75`). Fallback on `< 3` days: previously calibrated value for that block, then calibrated `night`, else `block.default_w`. |
| **`pv_factor`** *(strictly physical)* | `0.85` | `[0.50, 1.30]` | Daily at **`03:15`** over yesterday (max 1×/day); **≥ 60% full-day forecast coverage** (DST-exact), **≥ 1.0 kWh** raw forecast, and **≥ 80% coverage** on daylight quarters (`pv_raw > 20 W`) | $`\text{ratio} = \text{clip}(\text{kWh}_{\text{pv,actual,paired}} / \text{kWh}_{\text{pv,raw,paired}},\; 0.50,\; 1.30)`$, updated via EWMA ($`\alpha = 0.10`$): $`\text{pv\_factor}_{\text{new}} = 0.10 \cdot \text{ratio} + 0.90 \cdot \text{pv\_factor}_{\text{old}}`$. `pv_error_kwh` in `daily_summary` is computed over the same paired quarters. |
| **`measured_rte`** | `0.80` | `[0.74, 0.86]` | Evaluated on every **`30 s` poll**; requires **clean confirmed SoC** (`is_settled` and `soc_raw == soc_filtered`) and **calm battery** (`ac_power_w is not None` and `abs(AC) <= 50 W`) or immediately post-100% balance; updates only once **≥ 7 days AND ≥ 15.0 kWh** charged | From cumulative Marstek counters (`33000`/`33002`), SoC-compensated in AC-dischargeable kWh: $`\text{RTE}_{\text{window}} = \frac{\Delta E_{\text{dis}} + \Delta E_{\text{soc,ac}}}{\Delta E_{\text{chg}}}`$, EWMA ($`\alpha = 0.05`$). `measured_rte` and all 4 anchor keys commit in one atomic transaction. |

- **Counter rollback & plausibility guard on `measured_rte`:** a negative counter delta ($`\Delta E_{\text{chg}} < 0`$ or $`\Delta E_{\text{dis}} < 0`$, e.g., firmware counter reset) or window RTE outside `[0.50; 1.00]` resets only the anchor without altering `measured_rte`.
- **Standby self-consumption in quiet weeks:** inverter standby loss (`~10–12 W`, ~`1.8 kWh/week`) slightly pulls measured RTE down in low-throughput weeks; the slow EWMA (`α = 0.05`) and `0.74` floor keep it bounded.

### 5.2 Offline Caches, Daily Backups & CLI Diagnostics

- **Persistent EPEX & PV cache:** fresh fetches are persisted to `cached_price_slots_json` and `cached_pv_forecast_json`. On reboot during an external outage, `_restore_forecast_caches()` restores slots from today `00:00` and splits at `current_q` so an earlier morning gap never truncates active evening or tomorrow prices.
- **Operational daily counters (`daily_counters_json`):** `modbus_writes`, `bms_glitches`, and `p1_stale_seconds` are tracked per local calendar day (up to 3 days retained), snapshotted on the main event loop for thread safety, and flushed only on quarter rollover, `03:15`, and `stop()`.
- **Automated daily SQLite backup (`03:20` local):** runs on a worker thread over a dedicated read-only connection (`PRAGMA query_only = ON`, never blocking the main `RLock`), writes to `.tmp`, atomically swaps via `os.replace()` into `<storage.backup_dir>/venuspilot-YYYY-MM-DD.db` (default `/data/backups/`), removes `.tmp` on failure, and retains the newest `storage.backup_retention_days` (`7`) backups.
- **CLI diagnostics (`python -m venuspilot.cli`):**
  - `report --days 7`: prints daily and total/average gross and net savings (after `degradation_eur_per_kwh`), charged/discharged kWh, real Modbus writes, BMS glitches, P1 stale seconds, and current calibration.
  - `regret --days 14 [--deg 0.03]`: read-only offline regret analysis on real `telemetry_15m` data (works in both Shadow Mode and live mode; analyzes days with `>= 72` valid quarters). Compares dumb 24/7 self-consumption and VenusPilot (planned modes plus live metered `batt_ac_avg_w` when available) against a perfect-foresight LP oracle (`_solve_lp`) on exact actual load and PV, including PV forecast MAE/bias and per-block load diagnostics.
  - `plan-once --soc 50 [--ev]`: fetches live 15m EPEX (`include_past_today=True` for full-day reference) and Open-Meteo and prints the first 32 planned quarters.
  - `probe-modbus [--test-neutral] [--test-charge-order]`: verifies live Modbus registers, `33000–33003` scaling, `44003 = 0` behavior, and the `42000`/`42010` write order.
  - `probe-homey`: read-only check of Bearer token, all 7 AVD capabilities, and 1 Insights log.

### 5.3 Three-Layer Bounded Logging (`logging_utils.py`)

1. **In-memory ring buffer (`RingBufferLogHandler`):** thread-safe `collections.deque(maxlen=500)` attached to the `venuspilot` logger. Captures `WARNING`/`ERROR`/`CRITICAL` plus explicitly tagged `INFO` milestones (`extra={"event": "..."}`), leaving routine 30s-poll `INFO` noise out. Deduplicates repeats of `(logger_name, level, message)` within 5 minutes (`count` + `last_seen_utc`), truncates tracebacks to at most the **last 15 lines** (without locals), and sanitizes secrets (`X-API-Key`, `Authorization: Bearer`, `token=`, `WEBHOOK_SECRET`, `HOMEY_API_KEY`, and registered literals → `***`) in both messages and tracebacks.
2. **Bounded SQLite `event_log`:** persists important/milestone events with 5-minute deduplication and hard caps (**1,000 rows** / **30 days**), guarded against recursive writes if SQLite itself logs an error.
3. **Docker log rotation & boundary exception logging:** all three containers rotate `json-file` logs (`max-size: 10m`, `max-file: 5`), console output passes through `SanitizingFormatter`, and uncaught errors at API/service boundaries log full tracebacks via `logger.exception(...)`.

---

## 6. Runtime Cadence, HTTP API, Homey Integration & Failure Matrix

### 6.1 Schedule, HTTP API & Homey Integration (`scheduler.py`, `homey.py`, `api.py`)

- **Every 30 s (`poll_once`):**
  1. Polls `p1-bridge` (`?allow_stale=true`, validating `math.isfinite()` on `power_w` and kWh counters) and handles quarter rollover and `daily_counters_json` flushing.
  2. Polls Marstek Modbus (`32100–44003`), checks register drift, and clears any expired manual override (ensuring return to `AUTO` within 30 s).
  3. Updates `BalanceMonitor` and `measured_rte` (`soc_is_clean = soc_filter.is_settled and soc_raw == soc_filtered`).
  4. Runs EV safety checks and optional Homey live PV polling (each wrapped in its own `try/except` so step 5 quarter aggregation never skips).
- **Every 60 s (and on mode changes):** pushes all 7 AVD fields (`SoC`, `Power`, `Mode`, `Base load` = `night` block, `PV factor`, `RTE`, `Savings today`) via `PUT /api/manager/devices/device/<quote(id)>/capability/<quote(cap)>`. Before the first successful Modbus poll at startup (`latest_telemetry is None`), AVD pushes are skipped so Homey Insights never records a false `0%` SoC dip. Setting `homey_power_invert_sign: true` flips only the pushed power sign (`+ discharging / - charging`). Alerts call `GET <HOMEY_BASE_URL>/webhook?event=<event>&tag=<message>` (configurable via `homey_webhook_path`, strictly monotonic 30-minute cooldown).
- **Every 15 min (`:00/:15/:30/:45 + 3s`):** refreshes external EPEX and Open-Meteo data under `_fetch_lock` **before** acquiring `_plan_lock`, so slow external APIs never block `POST /api/ev`. `build_plan()` runs via `asyncio.to_thread()`, Modbus applies per-register write-on-change, and Homey pushes/alerts are dispatched strictly after releasing `_plan_lock`.
- **HTTP API & Interactive OpenAPI/Swagger (`venuspilot`, port `8080`):**
  - `GET /docs`, `GET /redoc`, `GET /openapi.json`: full interactive Swagger UI (with `APIKeyHeader` **Authorize** support for `X-API-Key`), ReDoc, and OpenAPI schema documenting every endpoint, typed Pydantic model, example payload, and error response (`401`, `409`, `422`, `503`).
  - `GET /health`: returns HTTP `200` (or `503` if any background task exited or `last_poll_attempt_at` / `last_plan_attempt_at` exceed staleness limits outside the 120s startup grace period).
  - `GET /api/status`: complete JSON status including mode, EV state, override, `circuit_breaker_open`, `days_since_balance`, battery telemetry, P1 reading, calibration (`load_profile_w`, `load_profile_quantiles`, `base_load_w`, `pv_factor`, `measured_rte`), and savings today.
  - `GET /api/schedule`: single-request JSON payload combining the 36-hour plan and all status fields needed by the widget.
  - `GET /schedule`: lightweight HTML/SVG page with zero external CDNs for Homey Dashboard. Fetches `GET /api/schedule` once per minute, renders price bars and a smooth expected SoC curve (`preserveAspectRatio="xMidYMid meet"`) strictly using `createElement`/`createElementNS`/`textContent` (zero `innerHTML`), and shows live status badges (`SHADOW MODE`, `EV_PAUSE`, `OVERRIDE`, `Modbus Circuit Breaker OPEN`).
  - `GET /api/logs`, `POST /api/ev`, and `POST /api/override`: authenticated strictly via the `X-API-Key` header using `hmac.compare_digest` on UTF-8 bytes (safe against non-ASCII headers; `?token=` query parameters are rejected and `uvicorn` runs with `access_log=False`). Payloads reject `NaN`/`Infinity` (`allow_inf_nan=False`), and raw bytes in validation errors are sanitized cleanly to HTTP `422`. Empty `WEBHOOK_SECRET` logs a `WARNING` in Shadow Mode and fails closed with `HTTP 503` in live mode (`DRY_RUN=false`).
    - `GET /api/logs`: read-only query over `source=all|memory|db|docker` (default `all`, deduplicated across memory & DB), `level=WARNING|INFO|ERROR|CRITICAL` (default `WARNING`), optional `component` filter, and `limit` (default `100`, clamped to hard max `500`). Executes SQLite reads via `asyncio.to_thread()`; `source=docker` returns host CLI instructions without accessing the Docker socket.
    - `POST /api/ev`: `{"charging": true}` engages `EV_PAUSE` immediately (`< 1 s`) and persists `ev_charging_since`; `{"charging": false}` persists `ev_release_at_utc` and releases after `45 s`. With `ev_device_id` configured, VenusPilot also polls the charger while idle (`180 s`, catching missed starts) and during `EV_PAUSE` (`600 s`, skipped while release debounce is already pending); `ev_max_pause_hours: 12` guarantees release with an alert if stuck.
    - `POST /api/override`: accepts `AUTO`, `CHARGE`, `HOLD`, `DISCHARGE`, and `EXPORT` (with optional `discharge_power_w`), resets the Modbus drift circuit breaker, and rejects `mode="EV_PAUSE"`, `mode="CHARGE"` with `charge_power_w=0`, and `mode="EXPORT"` with `discharge_power_w=0` with HTTP `422`. While EV charging is active and `ev_block_grid_charging=true`, `CHARGE` returns HTTP `409 Conflict` (unless `force: true`). Expired overrides are hidden immediately in `/api/status` and `/api/schedule` and cleared within 30 s by `poll_once()`.
- **24/7 liveness (`/health` & internal watchdog):** every background loop wraps its body in `try/except` and attaches a `done_callback` that sends `SIGTERM` on unexpected exit. Because Docker `restart: unless-stopped` does not automatically restart `unhealthy` containers, `_watchdog_loop` checks monotonic `last_poll_attempt_at` (`< 120 s`) and `last_plan_attempt_at` (`< 25 min`) every 30 s. Both timestamps update in `finally:` blocks so an offline Marstek or failing LP never causes a crash-loop. If a **stalled background task** stays unhealthy for `> 5 min` past the 120s startup grace period, the watchdog sends `SIGTERM` for a clean Docker restart.
- **Nightly maintenance (`_daily_maintenance_loop`, local time):**
  - **`03:10`:** 7-day Homey Insights sync (`last_insights_day` saved only on success).
  - **`03:15`:** `load_profile_w` and `pv_factor` calibration, `daily_summary` persistence, `telemetry_15m > 90 d` pruning, `event_log` pruning (`> 1,000` rows / `> 30 d`), and `PRAGMA wal_checkpoint(TRUNCATE)` (`last_calibration_day` recorded up front to prevent double `pv_factor` EWMA updates).
  - **`03:20`:** atomic SQLite backup (`last_backup_day` saved only on success).
- **CI (`.github/workflows/ci.yml`):** runs on `ubuntu-latest` (`linux/amd64`, Python 3.12) with `permissions: contents: read`. Verifies `pip install --require-hashes --no-deps -r requirements.lock` + `pip check`, installs dev tools constrained by the lockfile (`/tmp/constraints.txt`), runs `compileall`, `ruff check`, `config/config.yaml.example` validation, Markdown table & GitHub-safe MathJax validation (across `README.md`, `docs/*.md`, and `docs/nl/*.md`), and `pytest -v`.

### 6.2 Failure Mode Matrix

| Failure | Immediate System Behavior | Alert & Recovery |
| :--- | :--- | :--- |
| **VenusPilot container crashes during `CHARGE`** | Marstek charges up to at most `42011 TARGET_SOC` (block end SoC or 100% during balancing) and stops autonomously (`42010 -> 0`). | Docker restarts `venuspilot` (`restart: unless-stopped`); `active_mode`, `balance_high_soc_elapsed_s`, and EPEX/PV caches restore from SQLite. |
| **Silent hang / deadlock in a background loop** | `/health` returns HTTP `503`; after `> 5 min` on `last_poll_attempt_at` or `last_plan_attempt_at`, the internal watchdog sends `SIGTERM`. | Clean process shutdown with SQLite flush so Docker `restart: unless-stopped` brings the container back up. |
| **Homey Energy Dongle offline or corrupt DSMR frames** | `p1-bridge` rejects non-ASCII bytes (`>= 0x80`), empty or corrupt checksums (`allow_empty_crc=False`, `bang+5`), and spikes `> 30 kW`; after `15 s` (monotonic), serves HTTP `503` (or `0 W` in `stale_http_mode=zero`) + reconnect backoff (`1–30 s`). | After `60 s`, VenusPilot sends a Homey alert and recovery notice; `QuarterAccumulator` rejects post-outage meter totals (`> 90 s` from quarter boundary). |
| **Marstek Modbus TCP (`:502`) unreachable or register failure** | Socket closes immediately on error/timeout (`timeout=2s, retries=0, reconnect_delay=0`, TCP keepalive). After 3× failed read-backs on the same command, the drift circuit breaker opens (60 min cooldown; `_last_attempted` prevents reset loops). | `modbus_outage` alert after `180 s` (including persistent sentinel values; no watchdog crash-loop while polling continues); `CRITICAL` alert on open breaker; automatic half-open retry after 60 min or immediately on new mode/override. |
| **EnergyZero API down, `NaN`, or timestamp gap** | Individual `NaN`/`null` entries skipped; 1–2q gaps forward-filled, large gaps truncated; on boot from cached prices, earlier morning gaps never truncate active evening/tomorrow prices. | Legacy endpoint fallback, SQLite cache, and `last_full_day_buy_prices`; retried hourly (and every 15 min after 13:05 CET). |
| **EPEX cache exhausted (> 36 h) or `linprog` error** | Hard fallback to **`DISCHARGE`** (normal self-consumption) with no crash or stuck legacy mode. | Logs `ERROR`/`WARNING` and sends one Homey alert (`epex_cache_empty` or `planner_error`, 30m monotonic cooldown). |
| **Homey Pro reboot or unreachable** | `p1-bridge`, `astrameter`, and `venuspilot` continue running independently on Proxmox; Homey errors inside `poll_once()` never interrupt quarter aggregation. | Optional Homey EV polling (`180 s` idle / `600 s` active) catches missed EV starts and stops, backed by the hard 12 h `EV_PAUSE` timeout. |
| **BMS reports `0%` SoC or sentinel values (`65535`, `-2^31 W`)** | `SocGlitchFilter` holds last valid SoC until 3 polls agree within `±2%` (`is_settled` blocks startup `0%` in RTE); `poll()` rejects `abs(ac_w) > 5000` / `batt_v` outside `[0, 100] V`; read-back rejects `soc_raw` outside `[0, 100]`. | No false `CHARGE` trigger, no false `target_reached`, no poisoned RTE anchor, and no startup `0%` dip in Homey Insights. |
