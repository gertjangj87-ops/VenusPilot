# VenusPilot — Comprehensive Simulation Report & Parameter Study

> [!NOTE]
> Closed-loop **Netherlands-focused** simulation across **37 scenarios** (**1,968 simulated days / ~188,928 real 15-minute LP solves**) exercising the actual VenusPilot domain code (`build_plan`, Dutch 2027 Zonneplan dynamic tariffs, 5-block load calibration, 13:15 CET day-ahead publication, full-day `v_end`, anti-chatter hysteresis, `EV_PAUSE`, and 14-day cell balancing). Annualized scenarios simulate 4 representative seasonal blocks (Jan, Apr, Jul, Oct × 14 days = 56 days/config) scaled to 365 days.

**Geographic scope disclaimer:** All electricity tariffs, taxes/VAT, wholesale EPEX SPOT spreads, solar PV yields, household load profiles, hardware street prices, payback periods, and optimization results in this report are calibrated specifically for **the Netherlands**. In other countries — with different energy taxes, VAT rates, export/feed-in tariffs, grid capacity charges (e.g., Belgian *capaciteitstarief* or German EEG), solar irradiance, or wholesale bidding zones — **costs, profits, payback times, and optimal battery sizing or dispatch strategies may differ substantially**.

## 1. Synthetic World Benchmark Profile

The synthetic 15-minute world generator is calibrated against published Dutch reference benchmarks (**Nibud / Milieu Centraal 2025–2026**, **PVGIS Netherlands**, **EPEX SPOT NL 2024–2025**, and **Marstek Venus E 3.0** field measurements):

| Input Dimension | Simulated Model | Dutch Reference Benchmark |
| :--- | :--- | :--- |
| **Household load (excl. EV/HP)** | 1p `1665`, 2p `2582`, 4p `3905 kWh/yr` | 1p ~1,600–1,800 · 2p ~2,450–2,700 · 4p ~3,510–4,000 kWh/yr *(Nibud)* |
| **4 kWp South PV yield** | Jan `110`, Apr `446`, Jul `471`, Oct `238` (`~3795 kWh/yr`) | Jan ~110, Apr ~430, Jul ~495, Oct ~240 (`~3,800 kWh/yr`, *PVGIS NL*) |
| **EPEX daily bare spread** | Jan `€ 0.125`, Apr `€ 0.194`, Jul `€ 0.198`, Oct `€ 0.150` | Mean spot `€ 0.075–0.087`; typical daily spread `€ 0.12–0.18` *(EPEX NL)* |
| **Negative EPEX hours/yr** | `~458 h/yr` (mean bare `€ 0.081/kWh`) | `458 h` (2024) → `584 h` (2025) *(EPEX SPOT NL)* |
| **Marstek Venus E 3.0 physics** | 800 W (`4.70 kWh`, `81.0%` RTE) vs 2.5 kW (`4.45 kWh`, `79.5%` RTE), `8 W/unit` idle | `~4.6–4.7 kWh` usable @ 800 W, `79–82%` RTE, `7–8 W` idle, `~€ 1,050/unit` |

## 2. Parameter Assumptions & Modeling Methodology

### 2.1 Tariffs, Controller Defaults & Economic Accounting

| Parameter | Value | Rationale / Source |
| :--- | :--- | :--- |
| **2027 Dynamic Buy Tariff** | `1.21 × spot + € 0.1265/kWh` | Zonneplan 2027 (Belastingplan 2027): 21% VAT + € 0.0200 markup + € 0.1065 energy tax |
| **2027 Dynamic Export (Zonnebonus)** | `(spot + € 0.0200) × 1.10` (daylight & `> 0`); bare `spot` otherwise | Astronomical sunrise–sunset window; bare `spot` at night and when `spot + 0.02 <= 0` (unclamped) |
| **2027 Fixed Comparison Tariff** | `€ 0.280` buy / `€ 0.050` net export | Typical post-net-metering fixed contract net of feed-in fees (`terugleverkosten`) |
| **Battery Wear Cost (`c_deg`)** | `€ 0.02/kWh` discharged *(default)* | Calendar-life-oriented default (~200–300 cycles/yr); sensitivity also tests `€ 0.00` and `€ 0.06/kWh` |
| **Grid Arbitrage Margin (`m_arb`)** | `€ 0.01/kWh` on grid charge & export | Total hurdle above pure RTE is `€ 0.02 + € 0.01/0.80 = € 0.0325/kWh` on grid→house arbitrage, `€ 0.03/kWh` on PV→`EXPORT`, and `€ 0.02 + € 0.01/0.80 + € 0.01 = € 0.0425/kWh` on grid→`EXPORT`; PV→house storage stays at `c_deg` only |
| **Grid Export Trading (`EXPORT`)** | `allow_grid_export_arbitrage = true` | Splits LP discharge into house offset (`price_buy`) + grid export (`price_sell`, no double-EB refund); triggers Force Discharge (`42010=2`) only on lucrative peaks |
| **LP-Guided PV Passthrough** | `allow_pv_passthrough_hold = true` (`€ 0.02` min spread) | Uses RAM Standby (`42000=0x55AA`, `42010=0`) to export profitable morning PV before negative midday EPEX |
| **Load Calibration (P25/P50/P75)** | 5 daily blocks, 7-day window, `half_life = 5.0d` | Recency-weighted P25/P50/P75 quantiles: Tukey trimean (`0.25·P25 + 0.50·P50 + 0.25·P75`) in LP; `P75` protects Pass 2 PV unmasking |
| **Anti-Chatter & 15m Dips** | `mode_hysteresis_eur = € 0.010`, `min_charge_block_quarters = 2` (`€ 0.05` 1q exception) | Suppresses micro-switching while capturing sharp 15m EPEX dips |
| **Day-Ahead Publication** | `13:15 CET` daily horizon jump | Before 13:15 only today is known (+ full-day `v_end`); from 13:15 today + tomorrow |
| **LFP Cell Balancing** | Soft day 7–13, hard day 14 (paused on peaks) | Full 100% top-balance with taper confirmation & peak-price pause |
| **Gross vs. Net Savings** | Gross = cash bill diff (+ terminal SoC adj.); Net = Gross − `c_deg × kWh_dis` | **Simple Payback = CapEx ÷ Gross Cash Savings** (avoids double-counting CapEx + wear) |

### 2.2 Household, PV & Battery Hardware Assumptions

| Battery Setup | Units | Power Limit | Nominal / Usable AC | True RTE | Idle Draw | Est. Installed CapEx (NL 2026) |
| :--- | :---: | ---: | :---: | ---: | ---: | ---: |
| **1× Venus E (800 W plug-in)** | 1 | 800 W | 5.12 / 4.70 kWh | 81.0% | 8 W | € 1,050 |
| **1× Venus E (2,500 W unrestricted)** | 1 | 2,500 W | 5.12 / 4.45 kWh | 79.5% | 8 W | € 1,450 |
| **2× Venus E (1,600 W capped)** | 2 | 1,600 W | 10.24 / 9.40 kWh | 81.0% | 16 W | € 2,100 |
| **2× Venus E (5,000 W unrestricted)** | 2 | 5,000 W | 10.24 / 8.90 kWh | 79.5% | 16 W | € 2,700 |
| **3× Venus E (2,400 W capped)** | 3 | 2,400 W | 15.36 / 14.10 kWh | 81.0% | 24 W | € 3,150 |
| **3× Venus E (7,500 W unrestricted)** | 3 | 7,500 W | 15.36 / 13.35 kWh | 79.5% | 24 W | € 3,900 |

> [!TIP]
> **Config note for low-standby homes (`1p` and low-base `2p`):** Because a realistic 1-person Dutch home has a `~110 W` night standby load — and even a 2-person home can dip to `150–190 W` in summer (below VenusPilot's default `min_w: 200 W` floor) — the simulations use `min_w: 60 W` (`1p`) and `min_w: 100 W` (`2p`) in `calibration.load_profile_blocks`. Households with night standby below `200 W` should lower `min_w` to `80–120` in `config.yaml`.

> [!NOTE]
> **Methodological caveats:** Annualized tables extrapolate `4 × 14 = 56` simulated days/yr (`14d` per season) from synthetic Dutch EPEX/PV/load worlds (with constant `pv_factor` bias `0.85` vs `0.90` plus daily cloud variation, not historical KNMI/EPEX re-runs). The battery model uses a flat round-trip efficiency (`81.0%` at 800 W, `79.5%` at 2.5 kW) without a low-load inverter efficiency drop at `100–200 W`, which makes both VenusPilot and Dumb slightly optimistic during low-power night discharge.

## 3. Core Annualized Matrix — Households × Batteries × Solar PV

Comparison across **1-person**, **2-person**, and **4-person** households, **without PV (0 kWp)** and **with 4 kWp South PV**, scaling from **1 battery (800 W plug-in and 2,500 W unrestricted)** up to **2 and 3 batteries**.

![Annual Savings Matrix — Households x Batteries x Solar PV](charts/02_household_battery_pv_matrix.svg)

| Household | Solar PV | Battery Setup | Gross VP (€/yr) | Net VP (€/yr) | Net Dumb (€/yr) | VP Adv. (€/yr) | Payback (Gross) | Cycles/yr | Grid / PV Chg (kWh) | PV Self-Cons. |
| :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: |
| 1-Person | No PV | **1× 800 W** | € 81 | **€ 68** | € -13 | **+81 €** | 12.9 yr | 145 | 886 / 0 | — |
| 1-Person | No PV | **1× 2.5 kW** | € 126 | **€ 108** | € -13 | **+121 €** | 11.5 yr | 199 | 1133 / 0 | — |
| 1-Person | 4 kWp S | **1× 800 W** | € 184 | **€ 162** | € 85 | **+77 €** | 5.7 yr | 242 | 60 / 1367 | 21% → 46% |
| 1-Person | 4 kWp S | **1× 2.5 kW** | € 225 | **€ 196** | € 85 | **+112 €** | 6.5 yr | 317 | 106 / 1648 | 21% → 45% |
| 2-Person | No PV | **1× 800 W** | € 96 | **€ 80** | € -14 | **+94 €** | 10.9 yr | 177 | 1008 / 0 | — |
| 2-Person | No PV | **1× 2.5 kW** | € 146 | **€ 125** | € -14 | **+139 €** | 9.9 yr | 241 | 1324 / 0 | — |
| 2-Person | No PV | **2× 5.0 kW** | € 210 | **€ 178** | € -28 | **+207 €** | 12.8 yr | 179 | 1959 / 0 | — |
| 2-Person | No PV | **3× 7.5 kW** | € 268 | **€ 226** | € -40 | **+266 €** | 14.5 yr | 159 | 2629 / 0 | — |
| 2-Person | 4 kWp S | **1× 800 W** | € 212 | **€ 188** | € 128 | **+60 €** | 5.0 yr | 257 | 93 / 1414 | 28% → 57% |
| 2-Person | 4 kWp S | **1× 2.5 kW** | € 255 | **€ 228** | € 132 | **+96 €** | 5.7 yr | 300 | 121 / 1558 | 28% → 58% |
| 2-Person | 4 kWp S | **2× 1.6 kW (capped)** | € 309 | **€ 272** | € 155 | **+117 €** | 6.8 yr | 201 | 239 / 2133 | 28% → 63% |
| 2-Person | 4 kWp S | **2× 5.0 kW** | € 352 | **€ 310** | € 151 | **+158 €** | 7.7 yr | 241 | 410 / 2264 | 28% → 58% |
| 2-Person | 4 kWp S | **3× 2.4 kW (capped)** | € 355 | **€ 311** | € 166 | **+145 €** | 8.9 yr | 154 | 403 / 2400 | 28% → 63% |
| 2-Person | 4 kWp S | **3× 7.5 kW** | € 416 | **€ 364** | € 162 | **+201 €** | 9.4 yr | 198 | 912 / 2412 | 28% → 50% |
| 4-Person | No PV | **1× 800 W** | € 111 | **€ 92** | € -15 | **+107 €** | 9.4 yr | 206 | 1206 / 0 | — |
| 4-Person | No PV | **1× 2.5 kW** | € 170 | **€ 144** | € -15 | **+160 €** | 8.5 yr | 295 | 1662 / 0 | — |
| 4-Person | 4 kWp S | **1× 800 W** | € 228 | **€ 203** | € 161 | **+42 €** | 4.6 yr | 267 | 197 / 1356 | 38% → 69% |
| 4-Person | 4 kWp S | **1× 2.5 kW** | € 277 | **€ 248** | € 167 | **+81 €** | 5.2 yr | 329 | 329 / 1517 | 38% → 70% |
| 4-Person | 4 kWp S | **2× 5.0 kW** | € 363 | **€ 318** | € 196 | **+122 €** | 7.4 yr | 252 | 763 / 2082 | 38% → 68% |
| 4-Person | 4 kWp S | **3× 7.5 kW** | € 438 | **€ 380** | € 199 | **+181 €** | 8.9 yr | 217 | 1455 / 2242 | 38% → 58% |

### 3.1 Battery Scaling (800 W-Capped vs. Unrestricted) & Payback Analysis

![Battery Scaling and Simple Payback Period](charts/03_battery_scaling_payback.svg)

- **800 W plug-in vs. 2,500 W unrestricted (1 unit, 2p + 4 kWp PV):** Unrestricted 2.5 kW increases gross cash savings from `€ 212/yr` to `€ 255/yr` (`+43 €/yr`), because it captures cooking/appliance peaks above 800 W and charges faster in narrow negative-price troughs. However, once a `€ 400` dedicated 16 A circuit is included, simple payback shifts from **`5.0 yr`** to **`5.7 yr`** — the 800 W plug-in setup delivers the sharpest ROI per euro invested.
- **Diminishing returns & multi-unit economics at 2× and 3× batteries:** For a 2-person home with 4 kWp PV, gross savings grow from `€ 212/yr` (1× 800 W) → `€ 352/yr` (2× 5 kW) → `€ 416/yr` (3× 7.5 kW), while CapEx triples and idle draw grows from `8 W` to `24 W` (`~210 kWh/yr` standby overhead). With `EXPORT` trading enabled, VenusPilot strongly outperforms dumb self-consumption even on 2×–3× battery banks (`+158` to `+201 €/yr`) by monetizing midday solar troughs and cheap winter/spring spreads during evening peaks, yet marginal ROI still drops with each extra unit. A **2nd battery** shines primarily for **4-person families** (`€ 228` → `€ 363/yr`, payback `7.4 yr`) or all-electric heat-pump households (Section 5); a **3rd battery** is rarely economical at 2026 Dutch residential loads.
- **Without solar panels (pure EPEX arbitrage):** Dumb self-consumption loses money (`€ -14/yr`, pure idle draw), while VenusPilot generates positive cash savings (`€ 96/yr` gross, `€ 80/yr` net on 1× 800 W for 2p). Still, pure arbitrage without PV has a much longer payback (`10.9 yr`) than PV-backed self-consumption (`5.0 yr`) because every grid-charged kWh pays energy tax + VAT (`€ 0.1265`) and loses ~19% to RTE.

## 4. Seasonal Breakdown (Winter, Spring, Summer, Autumn)

![Seasonal Breakdown — Savings and Charging Sources](charts/04_seasonal_breakdown.svg)

| Season (30d eq.) | 2p + 4 kWp PV: VP Net | Dumb Net | VP Adv. | PV / Grid Chg | 2p No PV: VP Net | Dumb Net | VP Adv. |
| :--- | ---: | ---: | ---: | :---: | ---: | ---: | ---: |
| **Winter** | € 10.41 | € 6.39 | **+4.02 €** | 54 / 18 kWh | € 3.75 | € -1.11 | **+4.86 €** |
| **Spring** | € 20.16 | € 14.29 | **+5.87 €** | 150 / 1 kWh | € 8.64 | € -1.16 | **+9.80 €** |
| **Summer** | € 16.99 | € 7.07 | **+9.92 €** | 145 / 1 kWh | € 9.54 | € -0.92 | **+10.46 €** |
| **Autumn** | € 14.08 | € 14.34 | **-0.26 €** | 116 / 11 kWh | € 4.29 | € -1.52 | **+5.81 €** |

## 5. Parameter Sensitivity Analysis (Other Relevant Factors)

Each row varies one real-world parameter relative to the reference baseline (**2-Person + 4 kWp South PV + 1× 800 W**, Gross `€ 212/yr`, Net `€ 188/yr`, `257` cycles/yr, Payback `5.0 yr`). *(Note: Heat-pump rows use a 4-person home + 4 kWp PV to represent a realistic Dutch all-electric family house.)*

![Parameter Sensitivity Tornado Chart](charts/05_parameter_sensitivity_tornado.svg)

| Sensitivity Scenario | Gross VP (€/yr) | Net VP (€/yr) | Δ Net vs. Base | Net Dumb (€/yr) | VP Adv. (€/yr) | Payback | Cycles/yr | Grid / PV Chg (kWh) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **Baseline (2p · 4 kWp S · 1× 800 W)** | € 212 | **€ 188** | 0 € | € 128 | +60 € | 5.0 yr | 257 | 93 / 1414 |
| 4p + Heat Pump (+2.8 MWh/yr, 2× 5 kW) | € 396 | **€ 348** | +161 € | € 212 | **+136 €** | 6.8 yr | 269 | 1244 / 1793 |
| EPEX High Volatility (1.5× spreads, 2028+) | € 298 | **€ 272** | +84 € | € 163 | **+108 €** | 3.5 yr | 285 | 185 / 1476 |
| Wear cost € 0.00/kWh (calendar-life view) | € 215 | **€ 215** | +28 € | € 147 | **+68 €** | 4.9 yr | 276 | 142 / 1466 |
| PV: 8 kWp South (35° roof) | € 238 | **€ 210** | +23 € | € 127 | **+83 €** | 4.4 yr | 293 | 41 / 1682 |
| Unscheduled Evening EV (17:30–19:30) | € 233 | **€ 207** | +20 € | € 152 | **+55 €** | 4.5 yr | 273 | 191 / 1412 |
| Summer Air Conditioning (+850 W hot days) | € 222 | **€ 198** | +10 € | € 133 | **+65 €** | 4.7 yr | 261 | 102 / 1412 |
| EpexPredictor Forecast Tail (72h, ~1.7 ct MAE) | € 215 | **€ 191** | +3 € | € 128 | **+63 €** | 4.9 yr | 261 | 102 / 1438 |
| Smart EV (night/midday, grid-chg allowed) | € 204 | **€ 179** | -8 € | € 132 | **+48 €** | 5.2 yr | 262 | 260 / 1283 |
| Fixed 2027 Tariff (€0.28 buy / €0.05 exp) | € 190 | **€ 171** | -16 € | € 182 | **-11 €** | 5.5 yr | 205 | 81 / 1126 |
| Export Trading OFF (house-only LP) | € 182 | **€ 164** | -24 € | € 128 | **+36 €** | 5.8 yr | 199 | 92 / 1095 |
| PV: 4 kWp East-West (15° roof) | € 184 | **€ 162** | -25 € | € 102 | **+60 €** | 5.7 yr | 235 | 121 / 1270 |
| Wear cost € 0.06/kWh (conservative) | € 208 | **€ 144** | -44 € | € 90 | **+53 €** | 5.1 yr | 229 | 48 / 1298 |
| EPEX Low Volatility (0.6× spreads) | € 153 | **€ 132** | -56 € | € 100 | **+32 €** | 6.8 yr | 231 | 44 / 1321 |

### Key Sensitivity Insights

1. **Degradation hurdle (`€ 0.00` vs `€ 0.02` default vs `€ 0.06/kWh`):** Because an LFP battery running `~257` cycles/yr hits calendar age (~10–15 yr) well before cycle exhaustion (6,000 cycles), the default `€ 0.02/kWh` captures profitable autumn/winter spreads (`€ 212/yr` gross, `€ 188/yr` net, payback `5.0 yr`). Raising the hurdle to `€ 0.06/kWh` reduces gross cash savings to `€ 208/yr` (`229` cycles/yr), while `€ 0.00/kWh` reaches `€ 215/yr` (`276` cycles/yr).
2. **EPEX volatility is the single biggest market lever:** Moving from low volatility (`0.6×`, Net `€ 132/yr`) to high 2028+ renewable volatility (`1.5×`, Net `€ 272/yr`, Gross `€ 298/yr`) dramatically expands both arbitrage and negative-price PV avoidance.
3. **Fixed 2027 contract vs. Dynamic 2027:** Under a flat `€ 0.28` buy / `€ 0.05` net export contract, pure PV self-consumption earns `€ 190/yr` gross (`€ 171/yr` net, payback `5.5 yr`). The `-11 €/yr` delta vs. Dumb and `81 kWh/yr` grid charge come from VenusPilot's periodic 7-day LFP cell balancing in winter (which the dumb baseline does not model); on a flat contract with zero intraday spread, pure AstraMeter self-consumption is sufficient without EPEX scheduling.
4. **Smart EV vs. Evening EV (peak-aware `EV_PAUSE`):** With **Smart EV** charging in cheap night/midday hours, VenusPilot beats dumb self-consumption by **`+48 €/yr`** (`EV_PAUSE` prevents draining the home battery during cheap hours). On **unscheduled evening EV plug-ins**, peak-aware `EV_PAUSE` allows discharging during top-quartile peaks when cheap/PV refill follows, achieving **`+55 €/yr`** over dumb self-consumption.
5. **Heat pump + multi-battery synergy:** A 4-person all-electric heat-pump home achieves **`€ 396/yr` gross** (`€ 348/yr` net, payback **`6.8 yr`**) on 2× unrestricted Venus E (10.24 kWh / 5 kW), because winter heat-pump demand absorbs every stored kWh during peak tariff hours.
6. **East-West PV & Summer AC:** A `4 kWp East-West` roof yields slightly lower battery savings (`€ 162/yr`) because more solar is consumed directly without storage (`35%` vs `28%` direct self-consumption), while summer afternoon AC (`€ 198/yr`) consumes midday PV directly.
7. **Grid Export Trading (`EXPORT` mode, `allow_grid_export_arbitrage: true`):** Enabling active Force Discharge export adds **`+24 €/yr`** net (`+30 €/yr` gross, `279 kWh/yr` exported on 1× 800 W, shrinking payback from `5.8 yr` to `5.0 yr`). Most upside comes from solar time-shifting on negative midday troughs toward evening peaks (plus rare Dunkelflaute peaks like `stress_extreme`, `8.4 kWh` in 30d).

## 6. 30-Day Stress Tests, Calibration Convergence & 15-Minute Dispatch Traces

To verify closed-loop controller safety and live SQLite calibration convergence from cold defaults (`pv_factor = 0.850` vs truth `0.900`, `RTE = 80.0%` vs truth `81.0%`), all 4 stress tests start cold:

![15-Minute Dispatch Traces — Winter Arbitrage vs Summer Negative-Price Solar](charts/06_typical_24h_dispatch.svg)

| Stress Scenario (30d) | Net Dumb | Net VP | VP Adv. | Switches/day | CHARGE / HOLD / DIS / EXP / EV | Balance (100% / pauses) | End of 30d (`night` / `pv_f` / `RTE`) |
| :--- | ---: | ---: | ---: | ---: | :---: | :---: | :---: |
| **1. Winter** | € 5.88 | **€ 9.27** | **+3.39 €** | 6.2 | 5.0% / 74.8% / 20.1% / 0.2% / 0.0% | 4x / 0q | `200W` / `0.905` / `80.2%` |
| **2. Summer** | € 6.14 | **€ 16.84** | **+10.69 €** | 6.7 | 0.4% / 32.3% / 56.4% / 10.9% / 0.0% | 4x / 0q | `148W` / `0.894` / `80.2%` |
| **3. Extreme** | € 8.93 | **€ 27.26** | **+18.33 €** | 13.3 | 17.2% / 52.8% / 24.2% / 5.5% / 0.3% | 4x / 0q | `192W` / `0.906` / `80.2%` |
| **4. Day-14 Hard-Balance Stress Test** | € 3.09 | **€ 15.09** | **+12.00 €** | 13.6 | 18.8% / 50.8% / 29.9% / 0.5% / 0.0% | 4x / 10q | `200W` / `0.886` / `80.2%` |

### 1. Winter — Calibrated January (2p + 4 kWp, cold-start calibration)

Realistic January mix of windy low-spread days, normal winter days, and cold evening peaks (~110 kWh PV). Cold-starts calibration from defaults to verify live convergence.

- **Financials (30d):** No-battery bill `€ 47.84` → Dumb net `€ 5.88` → **VenusPilot net `€ 9.27`** (gross `€ 10.49`, VP advantage **`+3.39 €`**).
- **Switching & 13:15 jump:** `6.2` switches/day (`187` total, `7/30` immediate flips at 13:15). Zero anomalies.

<details>
<summary>Sample day trace (day 24, every 2 hours) — click to expand</summary>

| Time | Buy | Export | PV (W) | House+EV (W) | Mode | Battery (W) | SoC | Reason |
| :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :--- |
| 00:00 | € 0.234 | € 0.089 | 0 | 168 | `HOLD` | +0 | 25% | Hold — value € 0.30/kWh (charge < € 0.23, dis > € 0.32) |
| 02:00 | € 0.253 | € 0.104 | 0 | 245 | `HOLD` | +0 | 25% | Hold — value € 0.30/kWh (charge < € 0.23, dis > € 0.32) |
| 04:00 | € 0.245 | € 0.098 | 0 | 196 | `HOLD` | +0 | 27% | Hold — value € 0.30/kWh (charge < € 0.23, dis > € 0.32) |
| 06:00 | € 0.260 | € 0.111 | 0 | 261 | `HOLD` | +0 | 27% | Hold — value € 0.30/kWh (charge < € 0.23, dis > € 0.32) |
| 08:00 | € 0.370 | € 0.201 | 0 | 356 | `DISCHARGE` | -356 | 22% | Self-consumption — expensive quarter (€ 0.37/kWh) |
| 10:00 | € 0.280 | € 0.161 | 232 | 140 | `HOLD` | +93 | 16% | Hold — value € 0.30/kWh (charge < € 0.23, dis > € 0.32) |
| 12:00 | € 0.237 | € 0.122 | 706 | 158 | `HOLD` | +548 | 26% | Hold — absorbing free PV surplus |
| 14:00 | € 0.213 | € 0.101 | 500 | 154 | `CHARGE` | +800 | 47% | Cheap grid charge (€ 0.21) for peak (€ 0.46) |
| 16:00 | € 0.280 | € 0.162 | 120 | 255 | `HOLD` | +0 | 59% | Hold — value € 0.29/kWh (charge < € 0.22, dis > € 0.31) |
| 18:00 | € 0.433 | € 0.254 | 0 | 718 | `DISCHARGE` | -718 | 46% | Self-consumption — expensive quarter (€ 0.43/kWh) |
| 20:00 | € 0.400 | € 0.226 | 0 | 352 | `DISCHARGE` | -352 | 27% | Self-consumption — expensive quarter (€ 0.40/kWh) |
| 22:00 | € 0.255 | € 0.107 | 0 | 1412 | `HOLD` | +0 | 15% | Hold — minimum SoC reached |

</details>

### 2. Summer — Calibrated July & Negative Midday EPEX (2p + 4 kWp)

Realistic Dutch July PV (~495 kWh/mo) with weekend/sunny negative midday EPEX troughs (Zonnebonus 2027 daylight export, unclamped negative prices) and evening self-consumption.

- **Financials (30d):** No-battery bill `€ -5.60` → Dumb net `€ 6.14` → **VenusPilot net `€ 16.84`** (gross `€ 19.15`, VP advantage **`+10.69 €`**).
- **Switching & 13:15 jump:** `6.7` switches/day (`201` total, `4/30` immediate flips at 13:15). Zero anomalies.

<details>
<summary>Sample day trace (day 13, every 2 hours) — click to expand</summary>

| Time | Buy | Export | PV (W) | House+EV (W) | Mode | Battery (W) | SoC | Reason |
| :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :--- |
| 00:00 | € 0.218 | € 0.075 | 0 | 100 | `DISCHARGE` | -100 | 41% | Self-consumption — expensive quarter (€ 0.22/kWh) |
| 02:00 | € 0.212 | € 0.070 | 0 | 158 | `DISCHARGE` | -158 | 34% | Self-consumption — expensive quarter (€ 0.21/kWh) |
| 04:00 | € 0.212 | € 0.071 | 0 | 194 | `DISCHARGE` | -194 | 29% | Self-consumption — expensive quarter (€ 0.21/kWh) |
| 06:00 | € 0.211 | € 0.099 | 65 | 158 | `DISCHARGE` | -93 | 24% | Self-consumption — expensive quarter (€ 0.21/kWh) |
| 08:00 | € 0.226 | € 0.113 | 497 | 103 | `DISCHARGE` | +394 | 28% | Self-consumption — PV charging + standby for peak demand (€ 0.23/kWh) |
| 10:00 | € 0.185 | € 0.075 | 988 | 285 | `HOLD` | +704 | 42% | Hold — absorbing free PV surplus |
| 12:00 | € 0.083 | € -0.036 | 1330 | 246 | `HOLD` | +800 | 64% | Hold — absorbing free PV surplus |
| 14:00 | € 0.024 | € -0.085 | 1278 | 249 | `HOLD` | +800 | 88% | Hold — absorbing free PV surplus |
| 16:00 | € 0.171 | € 0.062 | 1099 | 257 | `DISCHARGE` | +0 | 100% | Self-consumption — PV charging + standby for peak demand (€ 0.17/kWh) |
| 18:00 | € 0.304 | € 0.183 | 698 | 496 | `EXPORT` | -800 | 93% | Grid export trading (€ 0.18/kWh export) |
| 20:00 | € 0.300 | € 0.180 | 280 | 288 | `EXPORT` | -800 | 64% | Grid export trading (€ 0.18/kWh export) |
| 22:00 | € 0.220 | € 0.077 | 0 | 226 | `DISCHARGE` | -226 | 50% | Self-consumption — expensive quarter (€ 0.22/kWh) |

</details>

### 3. Extreme — Autumn Storm (Negative) + Cold Dunkelflaute + EV (November)

First 15 days heavy North Sea windstorms (spot down to € -0.18 bare); last 15 days cold Dunkelflaute with evening peaks above € 0.65 all-in, plus 6 unscheduled evening EV sessions.

- **Financials (30d):** No-battery bill `€ 117.48` → Dumb net `€ 8.93` → **VenusPilot net `€ 27.26`** (gross `€ 29.19`, VP advantage **`+18.33 €`**).
- **EV protection:** Dumb drained `1.98 kWh` into the EV; VenusPilot blocked gray-hour EV drain and selectively discharged `9.70 kWh` only during extreme top-quartile peaks via peak-aware `EV_PAUSE` (`ev_allow_peak_discharge: true`).
- **Switching & 13:15 jump:** `13.3` switches/day (`399` total, `2/30` immediate flips at 13:15). Zero anomalies.

<details>
<summary>Sample day trace (day 17, every 2 hours) — click to expand</summary>

| Time | Buy | Export | PV (W) | House+EV (W) | Mode | Battery (W) | SoC | Reason |
| :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :--- |
| 00:00 | € 0.361 | € 0.194 | 0 | 168 | `HOLD` | +0 | 37% | Hold — value € 0.43/kWh (charge < € 0.33, dis > € 0.45) |
| 02:00 | € 0.362 | € 0.195 | 0 | 124 | `HOLD` | +0 | 37% | Hold — value € 0.43/kWh (charge < € 0.33, dis > € 0.45) |
| 04:00 | € 0.377 | € 0.207 | 0 | 200 | `HOLD` | +0 | 37% | Hold — value € 0.43/kWh (charge < € 0.34, dis > € 0.45) |
| 06:00 | € 0.376 | € 0.206 | 0 | 95 | `HOLD` | +0 | 37% | Hold — value € 0.43/kWh (charge < € 0.34, dis > € 0.45) |
| 08:00 | € 0.452 | € 0.318 | 0 | 382 | `DISCHARGE` | -382 | 35% | Self-consumption — expensive quarter (€ 0.45/kWh) |
| 10:00 | € 0.396 | € 0.267 | 249 | 168 | `HOLD` | +80 | 36% | Hold — value € 0.44/kWh (charge < € 0.34, dis > € 0.46) |
| 12:00 | € 0.326 | € 0.203 | 458 | 281 | `CHARGE` | +800 | 46% | Cheap grid charge (€ 0.33) for peak (€ 0.84) |
| 14:00 | € 0.343 | € 0.219 | 447 | 1402 | `CHARGE` | +800 | 69% | Cheap grid charge (€ 0.34) for peak (€ 0.86) |
| 16:00 | € 0.449 | € 0.315 | 96 | 267 | `HOLD` | +0 | 80% | Hold — value € 0.46/kWh (charge < € 0.36, dis > € 0.48) |
| 18:00 | € 0.749 | € 0.514 | 0 | 683 | `EXPORT` | -800 | 66% | Grid export trading (€ 0.51/kWh export) |
| 20:00 | € 0.678 | € 0.456 | 0 | 1356 | `DISCHARGE` | -800 | 37% | Self-consumption — expensive quarter (€ 0.68/kWh) |
| 22:00 | € 0.397 | € 0.223 | 0 | 268 | `HOLD` | +0 | 25% | Hold — value € 0.46/kWh (charge < € 0.36, dis > € 0.48) |

</details>

### 4. Day-14 Hard-Balance Stress Test — Peak Pause & Resume (December)

Starts at day 14 since last full balance (12% SoC) in dark December with sharp morning and evening peaks. Verifies `balancing_hard` pauses in `HOLD` on price peaks and finishes at 100%.

- **Financials (30d):** No-battery bill `€ 65.69` → Dumb net `€ 3.09` → **VenusPilot net `€ 15.09`** (gross `€ 16.99`, VP advantage **`+12.00 €`**).
- **Switching & 13:15 jump:** `13.6` switches/day (`408` total, `9/30` immediate flips at 13:15). Zero anomalies.

<details>
<summary>Sample day trace (day 1, every 2 hours) — click to expand</summary>

| Time | Buy | Export | PV (W) | House+EV (W) | Mode | Battery (W) | SoC | Reason |
| :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :--- |
| 00:00 | € 0.216 | € 0.074 | 0 | 129 | `CHARGE` | +800 | 18% | 100% cell balancing active (€ 0.22/kWh) |
| 02:00 | € 0.217 | € 0.075 | 0 | 241 | `CHARGE` | +800 | 41% | 100% cell balancing active (€ 0.22/kWh) |
| 04:00 | € 0.207 | € 0.067 | 0 | 187 | `CHARGE` | +800 | 65% | 100% cell balancing active (€ 0.21/kWh) |
| 06:00 | € 0.255 | € 0.106 | 0 | 223 | `CHARGE` | +800 | 88% | 100% cell balancing active (€ 0.25/kWh) |
| 08:00 | € 0.436 | € 0.256 | 0 | 430 | `HOLD` | +0 | 97% | 100% balancing paused — price peak (€ 0.44/kWh) |
| 10:00 | € 0.292 | € 0.173 | 319 | 225 | `CHARGE` | +0 | 100% | 100% cell balancing active (€ 0.29/kWh) |
| 12:00 | € 0.210 | € 0.098 | 704 | 177 | `DISCHARGE` | +0 | 100% | Self-consumption — PV charging + standby for peak demand (€ 0.21/kWh) |
| 14:00 | € 0.201 | € 0.090 | 643 | 1445 | `DISCHARGE` | -800 | 93% | Self-consumption — PV charging + standby for peak demand (€ 0.20/kWh) |
| 16:00 | € 0.247 | € 0.131 | 94 | 170 | `HOLD` | +0 | 95% | Hold — value € 0.25/kWh (charge < € 0.19, dis > € 0.27) |
| 18:00 | € 0.417 | € 0.240 | 0 | 698 | `DISCHARGE` | -698 | 80% | Self-consumption — expensive quarter (€ 0.42/kWh) |
| 20:00 | € 0.385 | € 0.213 | 0 | 476 | `DISCHARGE` | -476 | 59% | Self-consumption — expensive quarter (€ 0.38/kWh) |
| 22:00 | € 0.242 | € 0.095 | 0 | 299 | `HOLD` | +0 | 51% | Hold — value € 0.25/kWh (charge < € 0.19, dis > € 0.27) |

</details>

## 7. Practical Sizing & Configuration Conclusions

> [!IMPORTANT]
> On realistic Dutch 2025–2027 data, a single **800 W plug-in Marstek Venus E 3.0** paired with **solar PV** is the clear ROI sweet spot for 1-person, 2-person, and standard 4-person households. Upgrading to 2× unrestricted units pays back inside a 10-year LFP lifespan mainly for high-demand 4-person families with a heat pump or EV, or under steeper future EPEX volatility.

1. **1-Person Household (~1,665 kWh/yr):** Stick to **1× 800 W** (and only with solar PV for good payback). Lower `calibration.load_profile_blocks[0].min_w` to `80` in `config.yaml` so night standby calibrates accurately down to ~110 W.
2. **2-Person Household (~2,582 kWh/yr):** **1× 800 W** with 4 kWp PV gives the best payback (`~5–7 yr` gross cash); upgrading to 2,500 W adds modest cash savings that rarely recover a € 400 electrician fee unless you have high evening cooking/AC spikes. *(Note: On 2×–3× battery banks, PV self-consumption % can dip because the LP intentionally exports stored solar during expensive evening peaks via `EXPORT` for higher cash profit.)*
3. **4-Person Family (~3,905 kWh/yr) / Heat Pump (~6,700+ kWh/yr):** **1× 800 W** achieves the fastest payback, while **2× Venus E (10.24 kWh)** delivers substantially higher annual savings with payback inside LFP calendar life when combined with a heat pump or 6+ kWp PV.
4. **Without Solar Panels:** VenusPilot turns a negative-return dumb battery into positive annual savings via winter/spring EPEX arbitrage, yet payback remains long (>10 yr) due to energy tax + VAT + ~19% RTE loss on every grid-charged kWh.
5. **Quick Free Wins in Real Deployment:** Disable the Marstek off-grid backup socket & Bluetooth to minimize standby draw, keep `ev_block_grid_charging: false` if your fuse allows co-charging during cheap hours, and keep the default `degradation_eur_per_kwh: 0.02` + `min_arbitrage_margin_eur: 0.01` (or compare `0.02` vs `0.03` on your own live history via `cli.py regret --deg 0.03`).
