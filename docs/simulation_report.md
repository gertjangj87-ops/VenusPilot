# VenusPilot — 30-Day Simulation Report (7 Scenarios)

> [!NOTE]
> Closed-loop simulation over **30 days (~2,880 quarters, DST-dependent) per scenario** exercising the real VenusPilot logic (`build_plan`, 2027 Zonneplan tariffs, `usable_capacity_kwh = 4.70`, `min_arbitrage_margin_eur = 0.02`, `mode_hysteresis_eur = 0.015`, `min_charge_block_quarters = 2`, `€ 0.06/kWh` wear cost, `11 W` inverter standby loss, 13:15 CET day-ahead publication, full-day `v_end`, 14-day balancing with peak pause, and live SQLite calibration).

## 1. Summary — 30-Day Comparison

All figures are adjusted for terminal SoC differences. **Net savings** = gross electricity bill savings minus `€ 0.06/kWh` battery degradation per discharged kWh.

| Scenario | Gross Sav. Dumb | Net Sav. Dumb | Gross Sav. VenusPilot | Net Sav. VenusPilot | VP Advantage (net) | Cycles/mo | Switches/day | Grid Chg (kWh) | PV Chg (kWh) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **1. Winter** | € -0.68 | € -1.16 | € 16.20 | **€ 11.38** | **+12.54 €** | 17.1 | 7.7 | 89.3 | 8.1 |
| **2. Summer** | € 24.38 | € 17.00 | € 23.75 | **€ 16.60** | **-0.41 €** | 25.4 | 4.1 | 0.0 | 148.9 |
| **3. Spring with EV sessions** | € 21.96 | € 15.49 | € 24.52 | **€ 17.64** | **+2.15 €** | 24.4 | 6.9 | 13.1 | 126.8 |
| **4. Flat prices** | € 7.10 | € 3.22 | € 6.55 | **€ 2.75** | **-0.47 €** | 13.5 | 3.6 | 6.3 | 75.0 |
| **5. Extreme** | € -2.17 | € -2.37 | € 28.75 | **€ 23.17** | **+25.54 €** | 19.8 | 8.7 | 112.9 | 2.3 |
| **6. Hard-balance stress test** | € -1.61 | € -1.89 | € 23.76 | **€ 16.60** | **+18.49 €** | 25.4 | 12.0 | 141.5 | 5.7 |
| **7. Summer heatwave + AC** | € 12.56 | € 9.02 | € 23.23 | **€ 17.62** | **+8.60 €** | 19.9 | 7.2 | 45.2 | 69.2 |

```mermaid
xychart-beta
    title "Net 30-day savings (EUR, after 0.06/kWh wear): VenusPilot vs Dumb Self-Consumption"
    x-axis ["winter", "summer", "spring_ev", "flat", "extreme", "hard_balance", "summer_ac"]
    y-axis "Net savings (EUR)" -2.8 --> 26.6
    bar [11.38, 16.60, 17.64, 2.75, 23.17, 16.60, 17.62]
    line [-1.16, 17.00, 15.49, 3.22, -2.37, -1.89, 9.02]
```
*(Bars = VenusPilot net savings; line = Dumb 24/7 self-consumption net savings.)*

## 2. Switching Behavior, Price Spread & Calibration Convergence

| Scenario | CHARGE % | HOLD % | DISCHARGE % | EV_PAUSE % | Avg Grid Chg Price | Avg Discharge Price | Balance (100% / peak pauses) | End Calibration (`base` / `pv_f` / `RTE`) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | :---: | :---: |
| **winter** | 16.5% | 68.6% | 14.9% | 0.0% | € 0.189 | € 0.441 | 3x / 0q | `435W` / `0.899` / `80.2%` (4 upd) |
| **summer** | 0.0% | 20.7% | 79.3% | 0.0% | — | € 0.263 | 4x / 0q | `351W` / `0.899` / `80.2%` (4 upd) |
| **spring_ev** | 2.8% | 49.9% | 43.2% | 4.1% | € 0.086 | € 0.304 | 4x / 0q | `395W` / `0.901` / `80.2%` (4 upd) |
| **flat** | 1.4% | 81.2% | 17.3% | 0.0% | € 0.245 | € 0.290 | 3x / 0q | `400W` / `0.887` / `80.2%` (4 upd) |
| **extreme** | 20.6% | 59.4% | 18.0% | 2.0% | € 0.197 | € 0.561 | 3x / 0q | `449W` / `0.894` / `80.2%` (4 upd) |
| **hard_balance** | 26.4% | 49.3% | 24.4% | 0.0% | € 0.218 | € 0.472 | 4x / 10q | `436W` / `0.898` / `80.2%` (4 upd) |
| **summer_ac** | 11.3% | 53.9% | 34.8% | 0.0% | € 0.075 | € 0.323 | 3x / 0q | `362W` / `0.899` / `80.2%` (4 upd) |

*(Simulation ground truth for calibration checks: `true_pv_factor = 0.900` vs initial `0.850`, `true_rte = 81.0%` vs initial `80.0%`, `night` base load `340–430 W` depending on scenario.)*

### Converged 5-Block Load Profile (`load_profile_w`, median of 7 daily means)

| Scenario | `night` (00–07) | `morning` (07–12) | `afternoon` (12–17) | `evening_peak` (17–21) | `late_evening` (21–24) |
| :--- | ---: | ---: | ---: | ---: | ---: |
| **winter** | 435 W | 520 W | 446 W | 861 W | 572 W |
| **summer** | 351 W | 432 W | 372 W | 1025 W | 460 W |
| **spring_ev** | 395 W | 459 W | 402 W | 1076 W | 491 W |
| **flat** | 400 W | 479 W | 421 W | 1104 W | 512 W |
| **extreme** | 449 W | 543 W | 447 W | 869 W | 574 W |
| **hard_balance** | 436 W | 514 W | 443 W | 905 W | 544 W |
| **summer_ac** | 362 W | 436 W | 1274 W | 1020 W | 469 W |

*(Heatwave check `summer_ac`: `afternoon` climbed above `1,000 W` after **4 days** of heatwave and ended at `1274 W`, while `night` stayed clean at `362 W` and `pv_factor` at `0.899`.)*

## 3. Scenario Analysis & Representative Day Trace

### 1. Winter — High EPEX spread & low solar (January)

Short, cloudy winter days (low PV) with large wind-driven night/peak spreads (€ 0.04–0.10 bare at night vs € 0.24–0.40 bare during the evening peak).

- **Financials (30d):** No-battery bill `€ 114.15` → Dumb self-consumption net `€ -1.16` (`8.1 kWh` discharged) → **VenusPilot net `€ 11.38`** (`80.4 kWh` discharged, advantage **`+12.54 €`**).
- **Switching & 13:15 horizon jump:** `7.7` mode switches/day (`230` total, of which `74` at price delta `< € 0.015/kWh`); out of `30` daily 13:15 jumps, `4` immediately flipped the active mode.
- **Sanity checks:** Zero anomalies (no discharge during EV, avg charge price < discharge price).

<details>
<summary>Sample day trace (day 12, every 2 hours) — click to expand</summary>

| Time | Buy | Export | PV (W) | House+EV (W) | Mode | Battery (W) | SoC | Reason |
| :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :--- |
| 00:00 | € 0.237 | € 0.111 | 0 | 420 | `HOLD` | +0 | 50% | Hold — saving battery for pricier hours (€ 0.52) |
| 02:00 | € 0.237 | € 0.111 | 0 | 414 | `HOLD` | +0 | 50% | Hold — saving battery for pricier hours (€ 0.52) |
| 04:00 | € 0.247 | € 0.120 | 0 | 507 | `HOLD` | +0 | 50% | Hold — saving battery for pricier hours (€ 0.52) |
| 06:00 | € 0.271 | € 0.139 | 0 | 519 | `HOLD` | +0 | 50% | Hold — saving battery for pricier hours (€ 0.52) |
| 08:00 | € 0.352 | € 0.207 | 0 | 796 | `HOLD` | +0 | 50% | Hold — saving battery for pricier hours (€ 0.52) |
| 10:00 | € 0.293 | € 0.157 | 209 | 549 | `HOLD` | +0 | 50% | Hold — saving battery for pricier hours (€ 0.52) |
| 12:00 | € 0.222 | € 0.099 | 492 | 1707 | `CHARGE` | +800 | 53% | Cheap grid charge (€ 0.22) for peak (€ 0.52) |
| 14:00 | € 0.228 | € 0.104 | 430 | 371 | `CHARGE` | +800 | 69% | Cheap grid charge (€ 0.23) for peak (€ 0.52) |
| 16:00 | € 0.275 | € 0.143 | 78 | 395 | `HOLD` | +0 | 72% | Hold — saving battery for pricier hours (€ 0.52) |
| 18:00 | € 0.481 | € 0.313 | 0 | 1065 | `DISCHARGE` | -800 | 61% | Self-consumption — expensive quarter (€ 0.48/kWh) |
| 20:00 | € 0.404 | € 0.249 | 0 | 648 | `DISCHARGE` | -648 | 32% | Self-consumption — expensive quarter (€ 0.40/kWh) |
| 22:00 | € 0.280 | € 0.147 | 0 | 557 | `HOLD` | +0 | 29% | Hold — saving battery for pricier hours (€ 0.52) |

</details>

### 2. Summer — High PV & negative midday prices (July)

Long sunny summer days (4 kWp roof) with frequent negative midday EPEX prices (export below € 0.00 with no zero-clamp) and expensive evening hours.

- **Financials (30d):** No-battery bill `€ 6.88` → Dumb self-consumption net `€ 17.00` (`123.0 kWh` discharged) → **VenusPilot net `€ 16.60`** (`119.2 kWh` discharged, advantage **`-0.41 €`**).
- **Switching & 13:15 horizon jump:** `4.1` mode switches/day (`123` total, of which `65` at price delta `< € 0.015/kWh`); out of `30` daily 13:15 jumps, `1` immediately flipped the active mode.
- **Sanity checks:** Zero anomalies (no discharge during EV, avg charge price < discharge price).

<details>
<summary>Sample day trace (day 12, every 2 hours) — click to expand</summary>

| Time | Buy | Export | PV (W) | House+EV (W) | Mode | Battery (W) | SoC | Reason |
| :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :--- |
| 00:00 | € 0.257 | € 0.128 | 0 | 374 | `DISCHARGE` | -374 | 65% | Self-consumption — hysteresis (€ 0.26/kWh) |
| 02:00 | € 0.237 | € 0.112 | 0 | 250 | `HOLD` | +0 | 65% | Hold — saving battery for pricier hours (€ 0.41) |
| 04:00 | € 0.244 | € 0.117 | 0 | 357 | `HOLD` | +0 | 65% | Hold — saving battery for pricier hours (€ 0.41) |
| 06:00 | € 0.272 | € 0.141 | 35 | 376 | `DISCHARGE` | -341 | 63% | Self-consumption — expensive quarter (€ 0.27/kWh) |
| 08:00 | € 0.282 | € 0.149 | 312 | 595 | `DISCHARGE` | -284 | 52% | Self-consumption — expensive quarter (€ 0.28/kWh) |
| 10:00 | € 0.248 | € 0.120 | 658 | 301 | `HOLD` | +357 | 54% | Hold — absorbing free PV surplus |
| 12:00 | € 0.187 | € 0.070 | 864 | 398 | `HOLD` | +467 | 66% | Hold — absorbing free PV surplus |
| 14:00 | € 0.172 | € 0.058 | 1010 | 389 | `HOLD` | +621 | 81% | Hold — absorbing free PV surplus |
| 16:00 | € 0.228 | € 0.104 | 818 | 338 | `HOLD` | +481 | 97% | Hold — hysteresis (€ 0.23/kWh) |
| 18:00 | € 0.394 | € 0.241 | 609 | 1016 | `DISCHARGE` | -407 | 95% | Self-consumption — expensive quarter (€ 0.39/kWh) |
| 20:00 | € 0.362 | € 0.214 | 162 | 1625 | `DISCHARGE` | -800 | 70% | Self-consumption — expensive quarter (€ 0.36/kWh) |
| 22:00 | € 0.274 | € 0.142 | 0 | 498 | `DISCHARGE` | -498 | 53% | Self-consumption — expensive quarter (€ 0.27/kWh) |

</details>

### 3. Spring with EV sessions — Variable weather + 12 EV sessions (April)

Variable spring weather with 12 EV charging sessions of 7.4 kW (2–3 hours, often around 18:00–20:00). Verifies EV_PAUSE and confirms load calibration cleanly excludes EV peaks.

- **Financials (30d):** No-battery bill `€ 116.78` → Dumb self-consumption net `€ 15.49` (`107.8 kWh` discharged) → **VenusPilot net `€ 17.64`** (`114.7 kWh` discharged, advantage **`+2.15 €`**).
- **EV protection:** Dumb self-consumption drained `21.62 kWh` from the home battery into the EV; VenusPilot blocked this completely via `EV_PAUSE` (`0.00 kWh` discharged during EV).
- **Switching & 13:15 horizon jump:** `6.9` mode switches/day (`207` total, of which `89` at price delta `< € 0.015/kWh`); out of `30` daily 13:15 jumps, `0` immediately flipped the active mode.
- **PV masking on daytime/evening peaks:** `1.2 kWh` of actual grid import remained uncovered in `HOLD` (at `SoC > 30%`) because expected PV exceeded the 5-block load profile `load_profile_w` (causing the LP to see `net_load = 0`).
- **Sanity checks:** Zero anomalies (no discharge during EV, avg charge price < discharge price).

<details>
<summary>Sample day trace (day 12, every 2 hours) — click to expand</summary>

| Time | Buy | Export | PV (W) | House+EV (W) | Mode | Battery (W) | SoC | Reason |
| :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :--- |
| 00:00 | € 0.204 | € 0.084 | 0 | 382 | `HOLD` | +0 | 44% | Hold — saving battery for pricier hours (€ 0.41) |
| 02:00 | € 0.190 | € 0.073 | 0 | 366 | `HOLD` | +0 | 44% | Hold — saving battery for pricier hours (€ 0.41) |
| 04:00 | € 0.200 | € 0.081 | 0 | 299 | `HOLD` | +0 | 44% | Hold — saving battery for pricier hours (€ 0.41) |
| 06:00 | € 0.222 | € 0.099 | 0 | 372 | `DISCHARGE` | -372 | 40% | Self-consumption — expensive quarter (€ 0.22/kWh) |
| 08:00 | € 0.277 | € 0.144 | 163 | 641 | `DISCHARGE` | -478 | 22% | Self-consumption — expensive quarter (€ 0.28/kWh) |
| 10:00 | € 0.201 | € 0.082 | 614 | 323 | `HOLD` | +290 | 20% | Hold — saving battery for pricier hours (€ 0.41) |
| 12:00 | € 0.083 | € -0.016 | 722 | 433 | `CHARGE` | +800 | 27% | Negative EPEX price (€ 0.08/kWh) — charging |
| 14:00 | € 0.049 | € -0.044 | 783 | 320 | `CHARGE` | +800 | 51% | Negative EPEX price (€ 0.05/kWh) — charging |
| 16:00 | € 0.196 | € 0.077 | 710 | 353 | `HOLD` | +357 | 70% | Hold — absorbing free PV surplus |
| 18:00 | € 0.359 | € 0.212 | 324 | 8332 *(EV)* | `EV_PAUSE` | +0 | 68% | EV charging — discharging paused |
| 20:00 | € 0.338 | € 0.195 | 17 | 8075 *(EV)* | `EV_PAUSE` | +0 | 68% | EV charging — discharging paused |
| 22:00 | € 0.221 | € 0.098 | 0 | 422 | `HOLD` | +0 | 57% | Hold — saving battery for pricier hours (€ 0.43) |

</details>

### 4. Flat prices — Low volatility / anti-chatter stress test

30 days with very small EPEX spreads (~€ 0.04–0.06/kWh, well below RTE + € 0.06 + € 0.02 margin). Must avoid unprofitable grid charging while still capturing PV surplus and running 14d balancing.

- **Financials (30d):** No-battery bill `€ 70.09` → Dumb self-consumption net `€ 3.22` (`64.7 kWh` discharged) → **VenusPilot net `€ 2.75`** (`63.3 kWh` discharged, advantage **`-0.47 €`**).
- **Switching & 13:15 horizon jump:** `3.6` mode switches/day (`109` total, of which `100` at price delta `< € 0.015/kWh`); out of `30` daily 13:15 jumps, `3` immediately flipped the active mode.
- **PV masking on daytime/evening peaks:** `3.1 kWh` of actual grid import remained uncovered in `HOLD` (at `SoC > 30%`) because expected PV exceeded the 5-block load profile `load_profile_w` (causing the LP to see `net_load = 0`).
- **Sanity checks:** Zero anomalies (no discharge during EV, avg charge price < discharge price).

<details>
<summary>Sample day trace (day 12, every 2 hours) — click to expand</summary>

| Time | Buy | Export | PV (W) | House+EV (W) | Mode | Battery (W) | SoC | Reason |
| :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :--- |
| 00:00 | € 0.240 | € 0.114 | 0 | 492 | `HOLD` | +0 | 12% | Hold — minimum SoC reached |
| 02:00 | € 0.232 | € 0.108 | 0 | 500 | `HOLD` | +0 | 12% | Hold — minimum SoC reached |
| 04:00 | € 0.234 | € 0.109 | 0 | 411 | `HOLD` | +0 | 12% | Hold — minimum SoC reached |
| 06:00 | € 0.234 | € 0.109 | 0 | 440 | `HOLD` | +0 | 12% | Hold — minimum SoC reached |
| 08:00 | € 0.244 | € 0.117 | 19 | 666 | `HOLD` | +0 | 12% | Hold — minimum SoC reached |
| 10:00 | € 0.245 | € 0.118 | 284 | 431 | `HOLD` | +0 | 12% | Hold — minimum SoC reached |
| 12:00 | € 0.241 | € 0.115 | 687 | 382 | `HOLD` | +305 | 18% | Hold — absorbing free PV surplus |
| 14:00 | € 0.229 | € 0.105 | 780 | 496 | `HOLD` | +284 | 28% | Hold — absorbing free PV surplus |
| 16:00 | € 0.239 | € 0.113 | 388 | 389 | `HOLD` | +0 | 32% | Hold — saving battery for pricier hours (€ 0.30) |
| 18:00 | € 0.267 | € 0.136 | 82 | 1058 | `HOLD` | +0 | 32% | Hold — saving battery for pricier hours (€ 0.30) |
| 20:00 | € 0.274 | € 0.142 | 0 | 741 | `HOLD` | +0 | 32% | Hold — saving battery for pricier hours (€ 0.30) |
| 22:00 | € 0.232 | € 0.107 | 0 | 552 | `CHARGE` | +800 | 35% | Cheap grid charge (€ 0.23) for peak (€ 0.30) |

</details>

### 5. Extreme — Storm/negative prices + Dunkelflaute peaks (November)

First 15 days heavy wind with deeply negative prices (down to € -0.20 bare); last 15 days cold Dunkelflaute with evening peaks above € 0.70 all-in.

- **Financials (30d):** No-battery bill `€ 187.44` → Dumb self-consumption net `€ -2.37` (`3.4 kWh` discharged) → **VenusPilot net `€ 23.17`** (`93.0 kWh` discharged, advantage **`+25.54 €`**).
- **EV protection:** Dumb self-consumption drained `0.01 kWh` from the home battery into the EV; VenusPilot blocked this completely via `EV_PAUSE` (`0.00 kWh` discharged during EV).
- **Switching & 13:15 horizon jump:** `8.7` mode switches/day (`261` total, of which `71` at price delta `< € 0.015/kWh`); out of `30` daily 13:15 jumps, `3` immediately flipped the active mode.
- **Sanity checks:** Zero anomalies (no discharge during EV, avg charge price < discharge price).

<details>
<summary>Sample day trace (day 12, every 2 hours) — click to expand</summary>

| Time | Buy | Export | PV (W) | House+EV (W) | Mode | Battery (W) | SoC | Reason |
| :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :--- |
| 00:00 | € 0.253 | € 0.124 | 0 | 440 | `HOLD` | +0 | 98% | Hold — saving battery for pricier hours (€ 0.47) |
| 02:00 | € 0.265 | € 0.134 | 0 | 496 | `HOLD` | +0 | 98% | Hold — saving battery for pricier hours (€ 0.47) |
| 04:00 | € 0.256 | € 0.127 | 0 | 349 | `HOLD` | +0 | 98% | Hold — saving battery for pricier hours (€ 0.47) |
| 06:00 | € 0.273 | € 0.141 | 0 | 486 | `HOLD` | +0 | 98% | Hold — saving battery for pricier hours (€ 0.47) |
| 08:00 | € 0.339 | € 0.196 | 0 | 627 | `DISCHARGE` | -627 | 89% | Self-consumption — expensive quarter (€ 0.34/kWh) |
| 10:00 | € 0.272 | € 0.140 | 211 | 450 | `HOLD` | +0 | 77% | Hold — saving battery for pricier hours (€ 0.47) |
| 12:00 | € 0.243 | € 0.116 | 372 | 427 | `HOLD` | +0 | 77% | Hold — saving battery for pricier hours (€ 0.47) |
| 14:00 | € 0.200 | € 0.081 | 348 | 387 | `HOLD` | +0 | 77% | Hold — saving battery for pricier hours (€ 0.47) |
| 16:00 | € 0.285 | € 0.151 | 76 | 534 | `HOLD` | +0 | 77% | Hold — saving battery for pricier hours (€ 0.47) |
| 18:00 | € 0.455 | € 0.291 | 0 | 1108 | `DISCHARGE` | -800 | 56% | Self-consumption — expensive quarter (€ 0.45/kWh) |
| 20:00 | € 0.421 | € 0.263 | 0 | 747 | `DISCHARGE` | -747 | 27% | Self-consumption — expensive quarter (€ 0.42/kWh) |
| 22:00 | € 0.284 | € 0.150 | 0 | 604 | `HOLD` | +0 | 12% | Hold — minimum SoC reached |

</details>

### 6. Hard-balance stress test — Day-14 trigger + peak pause (December)

Starts on day 14 without a 100% balance at 12% SoC during dark December days with sharp morning and evening peaks. Tests end-to-end that `balancing_hard` pauses in `HOLD` during price peaks and resumes charging afterwards until 100% completion.

- **Financials (30d):** No-battery bill `€ 129.80` → Dumb self-consumption net `€ -1.89` (`4.6 kWh` discharged) → **VenusPilot net `€ 16.60`** (`119.3 kWh` discharged, advantage **`+18.49 €`**).
- **Switching & 13:15 horizon jump:** `12.0` mode switches/day (`359` total, of which `126` at price delta `< € 0.015/kWh`); out of `30` daily 13:15 jumps, `6` immediately flipped the active mode.
- **Sanity checks:** Zero anomalies (no discharge during EV, avg charge price < discharge price).

<details>
<summary>Sample day trace (day 1, every 2 hours) — click to expand</summary>

| Time | Buy | Export | PV (W) | House+EV (W) | Mode | Battery (W) | SoC | Reason |
| :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :--- |
| 00:00 | € 0.201 | € 0.082 | 0 | 444 | `CHARGE` | +800 | 15% | 100% cell balancing active (€ 0.20/kWh) |
| 02:00 | € 0.202 | € 0.083 | 0 | 455 | `CHARGE` | +800 | 39% | 100% cell balancing active (€ 0.20/kWh) |
| 04:00 | € 0.215 | € 0.093 | 0 | 470 | `CHARGE` | +800 | 64% | 100% cell balancing active (€ 0.22/kWh) |
| 06:00 | € 0.288 | € 0.154 | 0 | 452 | `CHARGE` | +800 | 88% | 100% cell balancing active (€ 0.29/kWh) |
| 08:00 | € 0.482 | € 0.314 | 0 | 642 | `HOLD` | +0 | 97% | 100% balancing paused — price peak (€ 0.48/kWh) |
| 10:00 | € 0.305 | € 0.167 | 116 | 350 | `CHARGE` | +0 | 100% | 100% cell balancing active (€ 0.30/kWh) |
| 12:00 | € 0.209 | € 0.089 | 371 | 473 | `HOLD` | +0 | 100% | Hold — saving battery for pricier hours (€ 0.51) |
| 14:00 | € 0.205 | € 0.084 | 285 | 345 | `HOLD` | +0 | 100% | Hold — saving battery for pricier hours (€ 0.53) |
| 16:00 | € 0.266 | € 0.136 | 45 | 567 | `HOLD` | +0 | 100% | Hold — saving battery for pricier hours (€ 0.53) |
| 18:00 | € 0.459 | € 0.295 | 0 | 986 | `DISCHARGE` | -800 | 85% | Self-consumption — expensive quarter (€ 0.46/kWh) |
| 20:00 | € 0.434 | € 0.274 | 0 | 695 | `DISCHARGE` | -695 | 56% | Self-consumption — expensive quarter (€ 0.43/kWh) |
| 22:00 | € 0.246 | € 0.119 | 0 | 494 | `HOLD` | +0 | 46% | Hold — saving battery for pricier hours (€ 0.53) |

</details>

### 7. Summer heatwave + AC — Partly cloudy PV + afternoon AC (+900 W, days 21–30)

Summer with modest/partly cloudy PV (`1.6 kW` peak, `cloud_mean=0.55`) and a 10-day heatwave (days 21–30) where air conditioning adds `+900 W` between 12:00 and 17:00, absorbing afternoon PV surplus. Verifies that `afternoon` adapts within ~3–4 days so VenusPilot grid-charges in cheap midday dips.

- **Financials (30d):** No-battery bill `€ 61.27` → Dumb self-consumption net `€ 9.02` (`59.1 kWh` discharged) → **VenusPilot net `€ 17.62`** (`93.4 kWh` discharged, advantage **`+8.60 €`**).
- **Transparent attribution:** out of the total **`+8.60 €`** net advantage, **`+5.62 €`** comes from the month-wide lower PV profile (`1.6 kW`, `cloud_mean=0.55`, identical run without AC) and **`+2.98 €`** comes from the incremental 10-day AC heatwave effect (`+900 W` between 12:00–17:00).
- **Switching & 13:15 horizon jump:** `7.2` mode switches/day (`216` total, of which `90` at price delta `< € 0.015/kWh`); out of `30` daily 13:15 jumps, `2` immediately flipped the active mode.
- **PV masking on daytime/evening peaks:** `5.7 kWh` of actual grid import remained uncovered in `HOLD` (at `SoC > 30%`) because expected PV exceeded the 5-block load profile `load_profile_w` (causing the LP to see `net_load = 0`).
- **Sanity checks:** Zero anomalies (no discharge during EV, avg charge price < discharge price).

<details>
<summary>Sample day trace (day 26, every 2 hours) — click to expand</summary>

| Time | Buy | Export | PV (W) | House+EV (W) | Mode | Battery (W) | SoC | Reason |
| :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :--- |
| 00:00 | € 0.257 | € 0.128 | 0 | 354 | `HOLD` | +0 | 44% | Hold — saving battery for pricier hours (€ 0.43) |
| 02:00 | € 0.262 | € 0.132 | 0 | 276 | `HOLD` | +0 | 44% | Hold — saving battery for pricier hours (€ 0.43) |
| 04:00 | € 0.263 | € 0.133 | 0 | 314 | `HOLD` | +0 | 44% | Hold — saving battery for pricier hours (€ 0.43) |
| 06:00 | € 0.266 | € 0.135 | 26 | 369 | `HOLD` | +0 | 44% | Hold — saving battery for pricier hours (€ 0.43) |
| 08:00 | € 0.304 | € 0.167 | 244 | 657 | `DISCHARGE` | -413 | 35% | Self-consumption — expensive quarter (€ 0.30/kWh) |
| 10:00 | € 0.235 | € 0.109 | 437 | 335 | `HOLD` | +103 | 21% | Hold — saving battery for pricier hours (€ 0.43) |
| 12:00 | € 0.083 | € -0.016 | 507 | 1282 | `CHARGE` | +800 | 34% | Negative EPEX price (€ 0.08/kWh) — charging |
| 14:00 | € 0.020 | € -0.068 | 715 | 1145 | `CHARGE` | +800 | 58% | Negative EPEX price (€ 0.02/kWh) — charging |
| 16:00 | € 0.204 | € 0.084 | 627 | 1228 | `HOLD` | +0 | 74% | Hold — saving battery for pricier hours (€ 0.43) |
| 18:00 | € 0.400 | € 0.246 | 372 | 882 | `DISCHARGE` | -510 | 64% | Self-consumption — expensive quarter (€ 0.40/kWh) |
| 20:00 | € 0.380 | € 0.229 | 168 | 688 | `DISCHARGE` | -519 | 43% | Self-consumption — expensive quarter (€ 0.38/kWh) |
| 22:00 | € 0.278 | € 0.145 | 0 | 434 | `DISCHARGE` | -434 | 19% | Self-consumption — expensive quarter (€ 0.28/kWh) |

</details>

## 4. Conclusions & Key Findings

> [!IMPORTANT]
> The 210-day simulation (~20,160 quarters, incl. 11 W standby loss) confirms that the hardened VenusPilot logic (full-day `v_end`, `mode_hysteresis_eur = 0.015`, `min_charge_block_quarters = 2`, and day-14 hard balance with peak pause) switches stably and profitably.

### What works reliably

1. **Strong advantage in winter & volatile markets:** In winter (avg grid charge `€ 0.189` vs discharge `€ 0.441`) and extreme markets (`€ 0.197` vs `€ 0.561`), VenusPilot achieves **`+12.54 €`** and **`+25.54 €`** net monthly advantage over dumb self-consumption.
2. **Loss prevention in flat markets (`min_arbitrage_margin_eur = 0.02`):** In the flat scenario, only `6.3 kWh` was grid-charged over 30 days (almost exclusively periodic 100% balancing), while `75.0 kWh` of PV surplus was still absorbed.
3. **EV protection works 100%:** In `spring_ev`, `EV_PAUSE` prevented `21.6 kWh` from draining into the EV (`0.0 kWh` discharged during EV), while calibrated `base_load_w` stayed clean at `395 W` (ground truth: `370 W`).
4. **Tight calibration convergence:** Across all scenarios, `pv_factor` converges within 30 days from `0.850` to `0.899`–`0.901` (ground truth `0.900`), `base_load_w` tracks true standby load accurately, and `measured_rte` moves smoothly toward ground truth (`81.0%`).
5. **Day-14 hard balance + peak pause verified end-to-end:** In `hard_balance`, the day-14 trigger paused `10q` in `HOLD` during price peaks (preserving charge progress) and completed 100% balancing `4x`.
6. **Reduced switching & EEPROM wear:** With `mode_hysteresis_eur = 0.015` and `min_charge_block_quarters = 2`, daily mode switches stay low (Winter `7.7/day`, Flat `3.6/day`, Summer `4.1/day`).

### Checklist for initial Shadow Mode

1. **Summer & heatwave (`summer` `-0.41 €`):**
   - The 5-block load profile captures realistic daytime and evening loads (`evening_peak` ~`861 W` in winter, `afternoon` ~`372 W` normal vs AC heatwave) without polluting `pv_factor`.
2. **Live hardware verification:** During Shadow Mode, verify with `probe-modbus --test-neutral --test-charge-order` and `probe-homey` that `44003 = 0`, `33000–33003` scaling, and the Homey `/webhook` path behave as expected on your hardware.
