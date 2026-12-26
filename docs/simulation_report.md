# VenusPilot — Comprehensive Simulation Report & Parameter Study

> [!NOTE]
> Closed-loop **Netherlands-focused** simulation across **59 scenarios** (**4,632 simulated days / ~444,672 real 15-minute LP solves**) exercising the actual VenusPilot domain code (`build_plan`, Dutch 2027 Zonneplan dynamic tariffs, 5-block load calibration, 13:15 CET day-ahead publication, full-day `v_end`, anti-chatter hysteresis, `EV_PAUSE`, and 14-day cell balancing). Annualized scenarios simulate 4 representative seasonal blocks (Jan, Apr, Jul, Oct × 21 days = 84 days/config) scaled to 365 days.

**Geographic scope disclaimer:** All electricity tariffs, taxes/VAT, wholesale EPEX SPOT spreads, solar PV yields, household load profiles, hardware street prices, payback periods, and optimization results in this report are calibrated specifically for **the Netherlands**. In other countries — with different energy taxes, VAT rates, export/feed-in tariffs, grid capacity charges (e.g., Belgian *capaciteitstarief* or German EEG), solar irradiance, or wholesale bidding zones — **costs, profits, payback times, and optimal battery sizing or dispatch strategies may differ substantially**.

## 1. Data Realism Audit (Before vs. After Calibration)

Before expanding the scenario matrix, we audited the original synthetic world generator against published Dutch benchmarks (**Nibud / Milieu Centraal 2025–2026**, **PVGIS Netherlands**, **EPEX SPOT NL 2024–2025**, and **Marstek Venus E 3.0** field tests). The original generator had several systematic biases that overstated winter arbitrage and summer solar yield:

| Input Dimension | Old Simulator | Calibrated Model (This Report) | Real Dutch Benchmark | Key Correction Made |
| :--- | :--- | :--- | :--- | :--- |
| **Household load (excl. EV/HP)** | Single profile: `4,417–5,079 kWh/yr` | 1p `1709`, 2p `2633`, 4p `3906 kWh/yr` | 1p ~1,600–1,800 · 2p ~2,450–2,700 · 4p ~3,510–4,000 kWh/yr *(Nibud)* | Split into 1p/2p/4p with weekday/weekend & seasonal shifts |
| **4 kWp South PV yield** | Jan `59`, Apr `382`, Jul `757`, Oct `192` kWh/mo | Jan `101`, Apr `439`, Jul `495`, Oct `254` (`~3867/yr`) | Jan ~110, Apr ~430, Jul ~495, Oct ~240 (`~3,800 kWh/yr`, *PVGIS NL*) | Fixed 55% July overestimate & 2× Jan underestimate; added AR(1) clouds |
| **EPEX daily bare spread** | Jan `€ 0.250`, Jul `€ 0.299` every day | Jan `€ 0.121`, Apr `€ 0.196`, Jul `€ 0.194`, Oct `€ 0.157` | Mean spot `€ 0.075–0.087`; typical daily spread `€ 0.12–0.18` *(EPEX NL)* | Added windy/calm/peak day mix, weekend effect & AR(1) 15m steps |
| **Negative EPEX hours/yr** | Implied `~888 h/yr` (74 h in July alone) | `~439 h/yr` (mean bare `€ 0.083/kWh`) | `458 h` (2024) → `584 h` (2025) *(EPEX SPOT NL)* | Calibrated weekday vs. weekend midday solar negative probabilities |
| **Marstek Venus E 3.0 physics** | 800 W only, `11 W` idle, `4.70 kWh` fixed | 800 W (`4.70 kWh`, `81.0%`) vs 2.5 kW (`4.45 kWh`, `79.5%`), `8 W/unit` | `~4.6–4.7 kWh` usable @ 800 W, `79–82%` RTE, `7–8 W` idle, `~€ 1,050/unit` | Modeled C-rate derating, per-unit idle scaling (`8/16/24 W`), & CapEx |
| **EV charging schedule** | 67% plugged in at 18:00–20:00 peak | Separate **Smart EV** (cheap night/midday) vs **Evening EV** scenarios | Dynamic EV owners schedule off-peak; occasional urgent evening plug-ins | Separated realistic smart charging from evening `EV_PAUSE` stress test |

![Data Realism Audit — Old vs Calibrated Model vs Dutch Benchmarks](charts/01_realism_benchmark.svg)

## 2. Parameter Assumptions & Modeling Methodology

### 2.1 Tariffs, Controller Defaults & Economic Accounting

| Parameter | Value | Rationale / Source |
| :--- | :--- | :--- |
| **2027 Dynamic Buy Tariff** | `1.21 × spot + € 0.1265/kWh` | Zonneplan 2027 (post-net-metering): 21% VAT + € 0.0200 markup + € 0.1065 energy tax |
| **2027 Dynamic Export Tariff** | `spot + € 0.0200/kWh` (unclamped) | No VAT, no energy tax; negative spot below `-€ 0.02` genuinely costs money to export |
| **2027 Fixed Comparison Tariff** | `€ 0.280` buy / `€ 0.050` net export | Typical post-net-metering fixed contract net of feed-in fees (`terugleverkosten`) |
| **Battery Wear Cost (`c_deg`)** | `€ 0.02/kWh` discharged *(default)* | Calendar-life-oriented default (~200–300 cycles/yr); sensitivity also tests `€ 0.00`, `€ 0.03`, `€ 0.06`, and `€ 0.10/kWh` |
| **Grid Arbitrage Margin (`m_arb`)** | `€ 0.01/kWh` on grid charge & export | Total hurdle above pure RTE is `€ 0.02 + € 0.01/0.80 = € 0.0325/kWh` on grid arbitrage and `€ 0.03/kWh` on `EXPORT`; PV storage stays at `c_deg` only |
| **Grid Export Trading (`EXPORT`)** | `allow_grid_export_arbitrage = true` | Splits LP discharge into house offset (`price_buy`) + grid export (`price_sell`); only triggers Force Discharge (`42010=2`) on rare lucrative peaks |
| **Load Calibration (P25/P50/P75)** | 5 daily blocks, 7-day window, `half_life = 5.0d` | Recency-weighted P25/P50/P75 quantiles: Tukey trimean (`0.25·P25 + 0.50·P50 + 0.25·P75`) in LP; `P75` protects Pass 2 PV unmasking |
| **Anti-Chatter Hysteresis** | `mode_hysteresis_eur = € 0.015`, `min_charge_block_quarters = 2` | Suppresses micro-switching (`HOLD <-> DISCHARGE`) and 15m noise spikes |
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
> **Config note for 1-person homes:** Because a realistic 1-person Dutch home has a `~110 W` night standby load (below VenusPilot's default `min_w: 200 W` floor), the `1p` simulations use `min_w: 60 W` in `calibration.load_profile_blocks`. Single-person households deploying VenusPilot should lower `min_w` to `80` in `config.yaml`.

## 3. Core Annualized Matrix — Households × Batteries × Solar PV

Comparison across **1-person**, **2-person**, and **4-person** households, **without PV (0 kWp)** and **with 4 kWp South PV**, scaling from **1 battery (800 W plug-in and 2,500 W unrestricted)** up to **2 and 3 batteries**.

![Annual Savings Matrix — Households x Batteries x Solar PV](charts/02_household_battery_pv_matrix.svg)

| Household | Solar PV | Battery Setup | Gross VP (€/yr) | Net VP (€/yr) | Net Dumb (€/yr) | VP Adv. (€/yr) | Payback (Gross) | Cycles/yr | Grid / PV Chg (kWh) | PV Self-Cons. |
| :--- | :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :---: |
| 1-Person | No PV | **1× 800 W** | € 86 | **€ 72** | € -14 | **+86 €** | 12.2 yr | 150 | 868 / 0 | — |
| 1-Person | No PV | **1× 2.5 kW** | € 134 | **€ 115** | € -14 | **+129 €** | 10.8 yr | 209 | 1173 / 0 | — |
| 1-Person | No PV | **2× 5.0 kW** | € 203 | **€ 172** | € -27 | **+200 €** | 13.3 yr | 172 | 1992 / 0 | — |
| 1-Person | No PV | **3× 7.5 kW** | € 267 | **€ 224** | € -39 | **+264 €** | 14.6 yr | 161 | 2838 / 0 | — |
| 1-Person | 4 kWp S | **1× 800 W** | € 183 | **€ 160** | € 97 | **+62 €** | 5.7 yr | 244 | 49 / 1380 | 20% → 45% |
| 1-Person | 4 kWp S | **1× 2.5 kW** | € 226 | **€ 199** | € 99 | **+100 €** | 6.4 yr | 299 | 99 / 1561 | 20% → 45% |
| 1-Person | 4 kWp S | **2× 5.0 kW** | € 306 | **€ 265** | € 106 | **+158 €** | 8.8 yr | 232 | 446 / 2142 | 20% → 42% |
| 1-Person | 4 kWp S | **3× 7.5 kW** | € 358 | **€ 307** | € 110 | **+197 €** | 10.9 yr | 192 | 962 / 2289 | 20% → 32% |
| 2-Person | No PV | **1× 800 W** | € 98 | **€ 82** | € -15 | **+97 €** | 10.7 yr | 174 | 1025 / 0 | — |
| 2-Person | No PV | **1× 2.5 kW** | € 154 | **€ 132** | € -15 | **+147 €** | 9.4 yr | 244 | 1381 / 0 | — |
| 2-Person | No PV | **2× 800 W** | € 142 | **€ 118** | € -29 | **+147 €** | 14.8 yr | 126 | 1534 / 0 | — |
| 2-Person | No PV | **2× 5.0 kW** | € 220 | **€ 187** | € -29 | **+217 €** | 12.3 yr | 180 | 2066 / 0 | — |
| 2-Person | No PV | **3× 800 W** | € 168 | **€ 140** | € -42 | **+181 €** | 18.7 yr | 101 | 1871 / 0 | — |
| 2-Person | No PV | **3× 7.5 kW** | € 277 | **€ 233** | € -42 | **+275 €** | 14.1 yr | 164 | 2853 / 0 | — |
| 2-Person | 4 kWp S | **1× 800 W** | € 210 | **€ 185** | € 130 | **+55 €** | 5.0 yr | 257 | 106 / 1389 | 27% → 56% |
| 2-Person | 4 kWp S | **1× 2.5 kW** | € 252 | **€ 226** | € 136 | **+90 €** | 5.7 yr | 299 | 156 / 1508 | 27% → 57% |
| 2-Person | 4 kWp S | **2× 800 W** | € 294 | **€ 257** | € 154 | **+103 €** | 7.1 yr | 196 | 273 / 2040 | 27% → 61% |
| 2-Person | 4 kWp S | **2× 5.0 kW** | € 339 | **€ 296** | € 151 | **+146 €** | 8.0 yr | 236 | 557 / 2097 | 27% → 54% |
| 2-Person | 4 kWp S | **3× 800 W** | € 331 | **€ 288** | € 162 | **+126 €** | 9.5 yr | 153 | 481 / 2274 | 27% → 59% |
| 2-Person | 4 kWp S | **3× 7.5 kW** | € 394 | **€ 342** | € 159 | **+184 €** | 9.9 yr | 196 | 1087 / 2224 | 27% → 45% |
| 4-Person | No PV | **1× 800 W** | € 112 | **€ 92** | € -15 | **+108 €** | 9.4 yr | 206 | 1195 / 0 | — |
| 4-Person | No PV | **1× 2.5 kW** | € 174 | **€ 147** | € -15 | **+163 €** | 8.3 yr | 305 | 1690 / 0 | — |
| 4-Person | No PV | **2× 5.0 kW** | € 246 | **€ 208** | € -30 | **+237 €** | 11.0 yr | 219 | 2491 / 0 | — |
| 4-Person | No PV | **3× 7.5 kW** | € 296 | **€ 249** | € -45 | **+294 €** | 13.2 yr | 176 | 3043 / 0 | — |
| 4-Person | 4 kWp S | **1× 800 W** | € 240 | **€ 215** | € 176 | **+39 €** | 4.4 yr | 270 | 196 / 1389 | 39% → 72% |
| 4-Person | 4 kWp S | **1× 2.5 kW** | € 292 | **€ 263** | € 185 | **+79 €** | 5.0 yr | 324 | 376 / 1446 | 39% → 71% |
| 4-Person | 4 kWp S | **2× 800 W** | € 340 | **€ 301** | € 213 | **+87 €** | 6.2 yr | 212 | 505 / 1984 | 39% → 76% |
| 4-Person | 4 kWp S | **2× 5.0 kW** | € 390 | **€ 344** | € 211 | **+133 €** | 6.9 yr | 258 | 1002 / 1908 | 39% → 66% |
| 4-Person | 4 kWp S | **3× 800 W** | € 379 | **€ 333** | € 214 | **+119 €** | 8.3 yr | 166 | 857 / 2124 | 39% → 73% |
| 4-Person | 4 kWp S | **3× 7.5 kW** | € 461 | **€ 401** | € 211 | **+190 €** | 8.5 yr | 226 | 1798 / 2038 | 39% → 53% |

### 3.1 Battery Scaling (800 W-Capped vs. Unrestricted) & Payback Analysis

![Battery Scaling and Simple Payback Period](charts/03_battery_scaling_payback.svg)

- **800 W plug-in vs. 2,500 W unrestricted (1 unit, 2p + 4 kWp PV):** Unrestricted 2.5 kW increases gross cash savings from `€ 210/yr` to `€ 252/yr` (`+43 €/yr`), because it captures cooking/appliance peaks above 800 W and charges faster in narrow negative-price troughs. However, once a `€ 400` dedicated 16 A circuit is included, simple payback shifts from **`5.0 yr`** to **`5.7 yr`** — the 800 W plug-in setup delivers the sharpest ROI per euro invested.
- **Diminishing returns & multi-unit economics at 2× and 3× batteries:** For a 2-person home with 4 kWp PV, gross savings grow from `€ 210/yr` (1× 800 W) → `€ 339/yr` (2× 5 kW) → `€ 394/yr` (3× 7.5 kW), while CapEx triples and idle draw grows from `8 W` to `24 W` (`~210 kWh/yr` standby overhead). With `EXPORT` trading enabled, VenusPilot strongly outperforms dumb self-consumption even on 2×–3× battery banks (`+146` to `+184 €/yr`) by monetizing midday solar troughs and cheap winter/spring spreads during evening peaks, yet marginal ROI still drops with each extra unit. A **2nd battery** shines primarily for **4-person families** (`€ 240` → `€ 390/yr`, payback `6.9 yr`) or all-electric heat-pump households (Section 5); a **3rd battery** is rarely economical at 2026 Dutch residential loads.
- **Without solar panels (pure EPEX arbitrage):** Dumb self-consumption loses money (`€ -15/yr`, pure idle draw), while VenusPilot generates positive cash savings (`€ 98/yr` gross, `€ 82/yr` net on 1× 800 W for 2p). Still, pure arbitrage without PV has a much longer payback (`10.7 yr`) than PV-backed self-consumption (`5.0 yr`) because every grid-charged kWh pays energy tax + VAT (`€ 0.1265`) and loses ~19% to RTE.

## 4. Seasonal Breakdown (Winter, Spring, Summer, Autumn)

![Seasonal Breakdown — Savings and Charging Sources](charts/04_seasonal_breakdown.svg)

| Season (30d eq.) | 2p + 4 kWp PV: VP Net | Dumb Net | VP Adv. | PV / Grid Chg | 2p No PV: VP Net | Dumb Net | VP Adv. |
| :--- | ---: | ---: | ---: | :---: | ---: | ---: | ---: |
| **Winter** | € 9.36 | € 5.74 | **+3.62 €** | 49 / 26 kWh | € 3.17 | € -1.26 | **+4.43 €** |
| **Spring** | € 19.23 | € 14.10 | **+5.13 €** | 145 / 2 kWh | € 9.13 | € -1.17 | **+10.30 €** |
| **Summer** | € 15.47 | € 6.77 | **+8.70 €** | 136 / 1 kWh | € 9.99 | € -1.00 | **+10.99 €** |
| **Autumn** | € 16.86 | € 16.30 | **+0.56 €** | 127 / 6 kWh | € 4.73 | € -1.43 | **+6.16 €** |

## 5. Parameter Sensitivity Analysis (Other Relevant Factors)

Each row varies one real-world parameter relative to the reference baseline (**2-Person + 4 kWp South PV + 1× 800 W**, Gross `€ 210/yr`, Net `€ 185/yr`, `257` cycles/yr, Payback `5.0 yr`). *(Note: Heat-pump rows use a 4-person home + 4 kWp PV to represent a realistic Dutch all-electric family house.)*

![Parameter Sensitivity Tornado Chart](charts/05_parameter_sensitivity_tornado.svg)

| Sensitivity Scenario | Gross VP (€/yr) | Net VP (€/yr) | Δ Net vs. Base | Net Dumb (€/yr) | VP Adv. (€/yr) | Payback | Cycles/yr | Grid / PV Chg (kWh) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **Baseline (2p · 4 kWp S · 1× 800 W)** | € 210 | **€ 185** | 0 € | € 130 | +55 € | 5.0 yr | 257 | 106 / 1389 |
| 4p + Heat Pump (+2.8 MWh/yr, 2× 5 kW) | € 420 | **€ 369** | +184 € | € 212 | **+157 €** | 6.4 yr | 286 | 1613 / 1607 |
| EPEX High Volatility (1.5× spreads, 2028+) | € 286 | **€ 259** | +74 € | € 161 | **+98 €** | 3.7 yr | 284 | 207 / 1443 |
| Wear cost € 0.00/kWh (calendar-life view) | € 212 | **€ 212** | +27 € | € 149 | **+63 €** | 4.9 yr | 275 | 153 / 1450 |
| 4p + Heat Pump (+2.8 MWh/yr, 1× 800 W) | € 233 | **€ 208** | +22 € | € 163 | **+44 €** | 4.5 yr | 267 | 382 / 1194 |
| PV: 8 kWp South (35° roof) | € 232 | **€ 205** | +20 € | € 133 | **+72 €** | 4.5 yr | 290 | 39 / 1650 |
| Unscheduled Evening EV (17:30–19:30) | € 227 | **€ 203** | +17 € | € 170 | **+32 €** | 4.6 yr | 262 | 131 / 1390 |
| PV: 6 kWp South (35° roof) | € 225 | **€ 199** | +13 € | € 133 | **+66 €** | 4.7 yr | 276 | 52 / 1560 |
| Home-Office / Homelab (+150 W 24/7) | € 222 | **€ 197** | +12 € | € 161 | **+36 €** | 4.7 yr | 261 | 189 / 1337 |
| Higher Battery RTE (85% optimal load) | € 221 | **€ 195** | +10 € | € 136 | **+59 €** | 4.8 yr | 272 | 123 / 1381 |
| Summer Air Conditioning (+850 W hot days) | € 218 | **€ 193** | +8 € | € 138 | **+55 €** | 4.8 yr | 260 | 111 / 1400 |
| Smart EV (night/midday, grid-chg allowed) | € 216 | **€ 192** | +6 € | € 144 | **+48 €** | 4.9 yr | 262 | 126 / 1390 |
| Smart EV (night/midday, grid-chg blocked) | € 215 | **€ 191** | +5 € | € 144 | **+47 €** | 4.9 yr | 260 | 116 / 1391 |
| Arbitrage margin € 0.00/kWh (no buffer) | € 211 | **€ 186** | +1 € | € 130 | **+56 €** | 5.0 yr | 266 | 130 / 1417 |
| High Standby Draw (18 W off-grid port ON) | € 205 | **€ 180** | -5 € | € 125 | **+55 €** | 5.1 yr | 257 | 108 / 1388 |
| Arbitrage margin € 0.05/kWh (strict) | € 198 | **€ 177** | -8 € | € 130 | **+47 €** | 5.3 yr | 223 | 54 / 1258 |
| Wear cost € 0.03/kWh (slightly tighter) | € 208 | **€ 172** | -13 € | € 121 | **+51 €** | 5.1 yr | 248 | 91 / 1355 |
| Lower Battery RTE (75% cold garage) | € 191 | **€ 169** | -16 € | € 121 | **+48 €** | 5.5 yr | 235 | 87 / 1393 |
| Fixed 2027 Tariff (€0.28 buy / €0.05 exp) | € 188 | **€ 169** | -16 € | € 178 | **-9 €** | 5.6 yr | 205 | 80 / 1112 |
| Export Trading OFF (house-only LP) | € 187 | **€ 167** | -18 € | € 130 | **+37 €** | 5.6 yr | 204 | 107 / 1099 |
| PV: 4 kWp East-West (15° roof) | € 184 | **€ 162** | -23 € | € 104 | **+58 €** | 5.7 yr | 238 | 149 / 1239 |
| Wear cost € 0.06/kWh (conservative) | € 198 | **€ 135** | -50 € | € 94 | **+42 €** | 5.3 yr | 224 | 60 / 1249 |
| EPEX Low Volatility (0.6× spreads) | € 151 | **€ 130** | -55 € | € 106 | **+24 €** | 6.9 yr | 224 | 43 / 1271 |
| Wear cost € 0.10/kWh (strict wear) | € 182 | **€ 91** | -94 € | € 57 | **+34 €** | 5.8 yr | 193 | 42 / 1086 |

### Key Sensitivity Insights

1. **Degradation hurdle (`€ 0.00` vs `€ 0.02` default vs `€ 0.03` vs `€ 0.06` vs `€ 0.10/kWh`):** Because an LFP battery running `~257` cycles/yr hits calendar age (~10–15 yr) well before cycle exhaustion (6,000 cycles), the default `€ 0.02/kWh` captures profitable autumn/winter spreads (`€ 210/yr` gross, `€ 185/yr` net, payback `5.0 yr`). Tightening to `€ 0.03/kWh` trims gross cash savings slightly to `€ 208/yr` (`248` cycles/yr, net `€ 172/yr`), whereas the older conservative `€ 0.06/kWh` drops gross cash savings to `€ 198/yr` (`224` cycles/yr). Setting `€ 0.00` pushes gross cash to `€ 212/yr` (`275` cycles/yr).
2. **EPEX volatility is the single biggest market lever:** Moving from low volatility (`0.6×`, Net `€ 130/yr`) to high 2028+ renewable volatility (`1.5×`, Net `€ 259/yr`, Gross `€ 286/yr`) dramatically expands both arbitrage and negative-price PV avoidance.
3. **Fixed 2027 contract vs. Dynamic 2027:** Under a flat `€ 0.28` buy / `€ 0.05` net export contract, pure PV self-consumption earns `€ 188/yr` gross (`€ 169/yr` net, payback `5.6 yr`). Notice that dumb 24/7 AstraMeter (`€ 178/yr`) actually beats the EPEX LP by `9 €/yr` on a flat tariff because with zero intraday spread, the LP's small `tie_breaker` slightly favors holding stored charge over immediate discharge. Takeaway: on a fixed flat contract, you do **not** need EPEX planning — run pure AstraMeter self-consumption.
4. **Smart EV vs. Evening EV & `ev_block_grid_charging`:** With **Smart EV** charging in cheap night/midday hours, VenusPilot beats dumb self-consumption by **`+48 €/yr`** (`EV_PAUSE` prevents draining the home battery during cheap hours), and keeping `ev_block_grid_charging: false` (`€ 192/yr`) matches or slightly beats blocking (`€ 191/yr`) because the battery can co-charge in the same cheap slots. By contrast, if you plug in an **unscheduled EV right on the 18:00 price peak**, unconditionally blocking discharge via `EV_PAUSE` saves `178 kWh/yr` of battery discharge into the car and still beats dumb self-consumption by **`+32 €/yr`** (`€ 203` vs Dumb `€ 170/yr`) thanks to arbitrage & `EXPORT` on non-EV days, though it trims VenusPilot's advantage versus Smart EV — because offsetting `800 W` of `€ 0.38/kWh` peak grid import is financially optimal whether the load is the oven or the EV! Use `EV_PAUSE` primarily for cheap/gray-hour EV sessions.
5. **Heat pump + multi-battery synergy:** A 4-person all-electric heat-pump home achieves `€ 233/yr` gross (payback `4.5 yr`) on 1× 800 W and **`€ 420/yr` gross** (`€ 369/yr` net, payback **`6.4 yr`**) on 2× unrestricted Venus E (10.24 kWh / 5 kW), because winter heat-pump demand absorbs every stored kWh during peak tariff hours.
6. **East-West PV & Standby Hygiene:** A `4 kWp East-West` roof yields slightly lower battery savings (`€ 162/yr`) simply because more solar is already consumed directly without needing storage (`35%` vs `27%` direct self-consumption). Higher idle standby (`18 W` vs `8 W`) costs **`€ 5/yr`** during idle quarters alone (and up to `~€ 18–20/yr` if an active backup/off-grid inverter draws `+10 W` continuously 24/7).
7. **Grid Export Trading (`EXPORT` mode, `allow_grid_export_arbitrage: true`):** Enabling active Force Discharge export adds **`+18 €/yr`** net (`+23 €/yr` gross, `253 kWh/yr` exported on 1× 800 W, shrinking payback from `5.6 yr` to `5.0 yr`). Crucially, most of this upside comes not from grid-to-grid trading (which Dutch VAT + energy tax keeps rare outside Dunkelflaute peaks like `stress_extreme`, `10.6 kWh` in 30d), but from **solar time-shifting in spring and summer**: absorbing surplus PV during negative midday troughs (`-€ 0.06/kWh` export) and exporting the surplus at `+€ 0.16/kWh` during evening peaks — which both earns a `+€ 0.22/kWh` spread and empties the battery for the next sunny day. Under high volatility (`1.5×`), exports rise further to `348 kWh/yr`.

## 6. 30-Day Stress Tests, Calibration Convergence & 15-Minute Dispatch Traces

To verify closed-loop controller safety and live SQLite calibration convergence from cold defaults (`pv_factor = 0.850` vs truth `0.900`, `RTE = 80.0%` vs truth `81.0%`), all 6 stress tests start cold:

![15-Minute Dispatch Traces — Winter Arbitrage vs Summer Negative-Price Solar](charts/06_typical_24h_dispatch.svg)

| Stress Scenario (30d) | Net Dumb | Net VP | VP Adv. | Switches/day | CHARGE / HOLD / DIS / EXP / EV | Balance (100% / pauses) | Converged (`night` / `pv_f` / `RTE`) |
| :--- | ---: | ---: | ---: | ---: | :---: | :---: | :---: |
| **1. Winter** | € 6.39 | **€ 9.77** | **+3.39 €** | 6.2 | 5.2% / 74.4% / 20.1% / 0.3% / 0.0% | 4x / 0q | `203W` / `0.905` / `80.2%` |
| **2. Summer** | € 6.63 | **€ 15.47** | **+8.84 €** | 6.5 | 0.3% / 31.1% / 58.5% / 10.1% / 0.0% | 4x / 0q | `147W` / `0.894` / `80.2%` |
| **3. Flat Market** | € 9.30 | **€ 9.27** | **-0.03 €** | 5.6 | 0.5% / 48.9% / 50.7% / 0.0% / 0.0% | 4x / 0q | `174W` / `0.899` / `80.2%` |
| **4. Extreme** | € 8.69 | **€ 26.59** | **+17.90 €** | 12.7 | 17.6% / 51.9% / 23.1% / 6.7% / 0.7% | 4x / 0q | `190W` / `0.906` / `80.2%` |
| **5. Day-14 Hard-Balance Stress Test** | € 3.38 | **€ 15.34** | **+11.96 €** | 13.5 | 18.9% / 50.5% / 29.5% / 1.2% / 0.0% | 4x / 10q | `201W` / `0.886` / `80.2%` |
| **6. Heatwave AC Adaptation** | € 5.90 | **€ 10.57** | **+4.67 €** | 9.3 | 7.3% / 29.4% / 60.7% / 2.7% / 0.0% | 4x / 0q | `150W` / `0.892` / `80.2%` |

### 1. Winter — Calibrated January (2p + 4 kWp, cold-start calibration)

Realistic January mix of windy low-spread days, normal winter days, and cold evening peaks (~110 kWh PV). Cold-starts calibration from defaults to verify live convergence.

- **Financials (30d):** No-battery bill `€ 48.38` → Dumb net `€ 6.39` → **VenusPilot net `€ 9.77`** (gross `€ 11.00`, VP advantage **`+3.39 €`**).
- **Switching & 13:15 jump:** `6.2` switches/day (`185` total, `7/30` immediate flips at 13:15). Zero anomalies.

<details>
<summary>Sample day trace (day 24, every 2 hours) — click to expand</summary>

| Time | Buy | Export | PV (W) | House+EV (W) | Mode | Battery (W) | SoC | Reason |
| :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :--- |
| 00:00 | € 0.234 | € 0.109 | 0 | 168 | `HOLD` | +0 | 23% | Hold — saving battery for pricier hours (€ 0.46) |
| 02:00 | € 0.253 | € 0.124 | 0 | 245 | `HOLD` | +0 | 23% | Hold — saving battery for pricier hours (€ 0.46) |
| 04:00 | € 0.245 | € 0.118 | 0 | 196 | `HOLD` | +0 | 26% | Hold — saving battery for pricier hours (€ 0.46) |
| 06:00 | € 0.260 | € 0.131 | 0 | 261 | `HOLD` | +0 | 26% | Hold — saving battery for pricier hours (€ 0.46) |
| 08:00 | € 0.370 | € 0.221 | 0 | 356 | `DISCHARGE` | -356 | 21% | Self-consumption — expensive quarter (€ 0.37/kWh) |
| 10:00 | € 0.280 | € 0.147 | 232 | 140 | `HOLD` | +93 | 16% | Hold — saving battery for pricier hours (€ 0.46) |
| 12:00 | € 0.237 | € 0.111 | 706 | 158 | `HOLD` | +548 | 26% | Hold — absorbing free PV surplus |
| 14:00 | € 0.213 | € 0.092 | 500 | 154 | `CHARGE` | +800 | 47% | Cheap grid charge (€ 0.21) for peak (€ 0.46) |
| 16:00 | € 0.280 | € 0.147 | 120 | 255 | `HOLD` | +0 | 58% | Hold — saving battery for pricier hours (€ 0.46) |
| 18:00 | € 0.433 | € 0.274 | 0 | 718 | `DISCHARGE` | -718 | 45% | Self-consumption — expensive quarter (€ 0.43/kWh) |
| 20:00 | € 0.400 | € 0.246 | 0 | 352 | `DISCHARGE` | -352 | 25% | Self-consumption — expensive quarter (€ 0.40/kWh) |
| 22:00 | € 0.255 | € 0.127 | 0 | 1412 | `HOLD` | +0 | 12% | Hold — minimum SoC reached |

</details>

### 2. Summer — Calibrated July & Negative Midday EPEX (2p + 4 kWp)

Realistic Dutch July PV (~495 kWh/mo) with weekend/sunny negative midday EPEX troughs (no zero-clamp on export) and evening self-consumption.

- **Financials (30d):** No-battery bill `€ -5.31` → Dumb net `€ 6.63` → **VenusPilot net `€ 15.47`** (gross `€ 17.70`, VP advantage **`+8.84 €`**).
- **Switching & 13:15 jump:** `6.5` switches/day (`195` total, `10/30` immediate flips at 13:15). Zero anomalies.

<details>
<summary>Sample day trace (day 13, every 2 hours) — click to expand</summary>

| Time | Buy | Export | PV (W) | House+EV (W) | Mode | Battery (W) | SoC | Reason |
| :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :--- |
| 00:00 | € 0.218 | € 0.095 | 0 | 100 | `DISCHARGE` | -100 | 45% | Self-consumption — expensive quarter (€ 0.22/kWh) |
| 02:00 | € 0.212 | € 0.090 | 0 | 158 | `DISCHARGE` | -158 | 38% | Self-consumption — expensive quarter (€ 0.21/kWh) |
| 04:00 | € 0.212 | € 0.091 | 0 | 194 | `DISCHARGE` | -194 | 33% | Self-consumption — expensive quarter (€ 0.21/kWh) |
| 06:00 | € 0.211 | € 0.090 | 65 | 158 | `DISCHARGE` | -93 | 28% | Self-consumption — covering peak demand with solar (€ 0.21/kWh) |
| 08:00 | € 0.226 | € 0.102 | 497 | 103 | `HOLD` | +0 | 28% | Hold (PV passthrough) — exporting solar (€ 0.10/kWh) to save room for cheaper hours |
| 10:00 | € 0.185 | € 0.068 | 988 | 285 | `HOLD` | +0 | 28% | Hold (PV passthrough) — exporting solar (€ 0.07/kWh) to save room for cheaper hours |
| 12:00 | € 0.083 | € -0.016 | 1330 | 246 | `HOLD` | +800 | 49% | Hold — absorbing free PV surplus |
| 14:00 | € 0.024 | € -0.065 | 1278 | 249 | `HOLD` | +800 | 73% | Hold — absorbing free PV surplus |
| 16:00 | € 0.171 | € 0.057 | 1099 | 257 | `DISCHARGE` | +800 | 97% | Self-consumption — PV charging + standby for peak demand (€ 0.17/kWh) |
| 18:00 | € 0.304 | € 0.167 | 698 | 496 | `EXPORT` | -800 | 92% | Grid export trading (€ 0.17/kWh export) |
| 20:00 | € 0.300 | € 0.163 | 280 | 288 | `EXPORT` | -800 | 63% | Grid export trading (€ 0.16/kWh export) |
| 22:00 | € 0.220 | € 0.097 | 0 | 226 | `DISCHARGE` | -226 | 52% | Self-consumption — expensive quarter (€ 0.22/kWh) |

</details>

### 3. Flat Market — Anti-Chatter & No Unprofitable Grid Charging (October)

30 days of suppressed EPEX spreads (~€ 0.04–0.06/kWh, well below RTE + € 0.02 + € 0.01). Verifies VenusPilot avoids losing grid-charge cycles while keeping mode switches low.

- **Financials (30d):** No-battery bill `€ 22.01` → Dumb net `€ 9.30` → **VenusPilot net `€ 9.27`** (gross `€ 11.12`, VP advantage **`-0.03 €`**).
- **Switching & 13:15 jump:** `5.6` switches/day (`167` total, `4/30` immediate flips at 13:15). Zero anomalies.

<details>
<summary>Sample day trace (day 12, every 2 hours) — click to expand</summary>

| Time | Buy | Export | PV (W) | House+EV (W) | Mode | Battery (W) | SoC | Reason |
| :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :--- |
| 00:00 | € 0.248 | € 0.121 | 0 | 157 | `HOLD` | +0 | 57% | Hold — saving battery for pricier hours (€ 0.30) |
| 02:00 | € 0.249 | € 0.122 | 0 | 170 | `HOLD` | +0 | 57% | Hold — saving battery for pricier hours (€ 0.30) |
| 04:00 | € 0.251 | € 0.123 | 0 | 119 | `HOLD` | +0 | 57% | Hold — saving battery for pricier hours (€ 0.30) |
| 06:00 | € 0.242 | € 0.115 | 0 | 222 | `HOLD` | +0 | 57% | Hold — saving battery for pricier hours (€ 0.30) |
| 08:00 | € 0.273 | € 0.141 | 29 | 340 | `HOLD` | +0 | 57% | Hold — saving battery for pricier hours (€ 0.30) |
| 10:00 | € 0.265 | € 0.134 | 492 | 95 | `DISCHARGE` | +398 | 60% | Self-consumption — PV charging + standby for peak demand (€ 0.26/kWh) |
| 12:00 | € 0.248 | € 0.120 | 754 | 214 | `DISCHARGE` | +540 | 74% | Self-consumption — hysteresis (€ 0.25/kWh) |
| 14:00 | € 0.242 | € 0.116 | 869 | 1610 | `HOLD` | +0 | 83% | Hold — absorbing free PV surplus |
| 16:00 | € 0.248 | € 0.121 | 563 | 166 | `HOLD` | +397 | 92% | Hold — absorbing free PV surplus |
| 18:00 | € 0.278 | € 0.146 | 68 | 620 | `DISCHARGE` | -552 | 88% | Self-consumption — expensive quarter (€ 0.28/kWh) |
| 20:00 | € 0.285 | € 0.151 | 0 | 386 | `DISCHARGE` | -386 | 69% | Self-consumption — expensive quarter (€ 0.28/kWh) |
| 22:00 | € 0.259 | € 0.129 | 0 | 1315 | `DISCHARGE` | -800 | 50% | Self-consumption — expensive quarter (€ 0.26/kWh) |

</details>

### 4. Extreme — Autumn Storm (Negative) + Cold Dunkelflaute + EV (November)

First 15 days heavy North Sea windstorms (spot down to € -0.18 bare); last 15 days cold Dunkelflaute with evening peaks above € 0.65 all-in, plus 6 unscheduled evening EV sessions.

- **Financials (30d):** No-battery bill `€ 117.20` → Dumb net `€ 8.69` → **VenusPilot net `€ 26.59`** (gross `€ 28.52`, VP advantage **`+17.90 €`**).
- **EV protection:** Dumb drained `1.98 kWh` into the EV; VenusPilot blocked it completely (`7.37 kWh`).
- **Switching & 13:15 jump:** `12.7` switches/day (`380` total, `5/30` immediate flips at 13:15). Zero anomalies.

<details>
<summary>Sample day trace (day 17, every 2 hours) — click to expand</summary>

| Time | Buy | Export | PV (W) | House+EV (W) | Mode | Battery (W) | SoC | Reason |
| :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :--- |
| 00:00 | € 0.361 | € 0.214 | 0 | 168 | `HOLD` | +0 | 54% | Hold — saving battery for pricier hours (€ 0.84) |
| 02:00 | € 0.362 | € 0.215 | 0 | 124 | `HOLD` | +0 | 54% | Hold — saving battery for pricier hours (€ 0.84) |
| 04:00 | € 0.377 | € 0.227 | 0 | 200 | `HOLD` | +0 | 54% | Hold — saving battery for pricier hours (€ 0.84) |
| 06:00 | € 0.376 | € 0.226 | 0 | 95 | `HOLD` | +0 | 54% | Hold — saving battery for pricier hours (€ 0.84) |
| 08:00 | € 0.452 | € 0.289 | 0 | 382 | `HOLD` | +0 | 54% | Hold — hysteresis (€ 0.45/kWh) |
| 10:00 | € 0.396 | € 0.243 | 249 | 168 | `HOLD` | +80 | 53% | Hold — saving battery for pricier hours (€ 0.84) |
| 12:00 | € 0.326 | € 0.185 | 458 | 281 | `CHARGE` | +800 | 62% | Cheap grid charge (€ 0.33) for peak (€ 0.84) |
| 14:00 | € 0.343 | € 0.199 | 447 | 1402 | `CHARGE` | +800 | 84% | Cheap grid charge (€ 0.34) for peak (€ 0.86) |
| 16:00 | € 0.449 | € 0.286 | 96 | 267 | `HOLD` | +0 | 94% | Hold — saving battery for pricier hours (€ 0.86) |
| 18:00 | € 0.749 | € 0.534 | 0 | 683 | `EXPORT` | -800 | 79% | Grid export trading (€ 0.53/kWh export) |
| 20:00 | € 0.678 | € 0.476 | 0 | 1356 | `DISCHARGE` | -800 | 49% | Self-consumption — expensive quarter (€ 0.68/kWh) |
| 22:00 | € 0.397 | € 0.243 | 0 | 268 | `HOLD` | +0 | 36% | Hold — saving battery for pricier hours (€ 0.86) |

</details>

### 5. Day-14 Hard-Balance Stress Test — Peak Pause & Resume (December)

Starts at day 14 since last full balance (12% SoC) in dark December with sharp morning and evening peaks. Verifies `balancing_hard` pauses in `HOLD` on price peaks and finishes at 100%.

- **Financials (30d):** No-battery bill `€ 65.98` → Dumb net `€ 3.38` → **VenusPilot net `€ 15.34`** (gross `€ 17.25`, VP advantage **`+11.96 €`**).
- **Switching & 13:15 jump:** `13.5` switches/day (`404` total, `8/30` immediate flips at 13:15). Zero anomalies.

<details>
<summary>Sample day trace (day 1, every 2 hours) — click to expand</summary>

| Time | Buy | Export | PV (W) | House+EV (W) | Mode | Battery (W) | SoC | Reason |
| :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :--- |
| 00:00 | € 0.216 | € 0.094 | 0 | 129 | `CHARGE` | +800 | 15% | 100% cell balancing active (€ 0.22/kWh) |
| 02:00 | € 0.217 | € 0.095 | 0 | 241 | `CHARGE` | +800 | 39% | 100% cell balancing active (€ 0.22/kWh) |
| 04:00 | € 0.207 | € 0.087 | 0 | 187 | `CHARGE` | +800 | 64% | 100% cell balancing active (€ 0.21/kWh) |
| 06:00 | € 0.255 | € 0.126 | 0 | 223 | `CHARGE` | +800 | 88% | 100% cell balancing active (€ 0.25/kWh) |
| 08:00 | € 0.436 | € 0.276 | 0 | 430 | `HOLD` | +0 | 97% | 100% balancing paused — price peak (€ 0.44/kWh) |
| 10:00 | € 0.292 | € 0.157 | 319 | 225 | `CHARGE` | +0 | 100% | 100% cell balancing active (€ 0.29/kWh) |
| 12:00 | € 0.210 | € 0.089 | 704 | 177 | `DISCHARGE` | +35 | 100% | Self-consumption — PV charging + standby for peak demand (€ 0.21/kWh) |
| 14:00 | € 0.201 | € 0.082 | 643 | 1445 | `DISCHARGE` | -800 | 93% | Self-consumption — PV charging + standby for peak demand (€ 0.20/kWh) |
| 16:00 | € 0.247 | € 0.119 | 94 | 170 | `HOLD` | +0 | 94% | Hold — saving battery for pricier hours (€ 0.47) |
| 18:00 | € 0.417 | € 0.260 | 0 | 698 | `DISCHARGE` | -698 | 79% | Self-consumption — expensive quarter (€ 0.42/kWh) |
| 20:00 | € 0.385 | € 0.233 | 0 | 476 | `DISCHARGE` | -476 | 56% | Self-consumption — expensive quarter (€ 0.38/kWh) |
| 22:00 | € 0.242 | € 0.115 | 0 | 299 | `HOLD` | +0 | 47% | Hold — saving battery for pricier hours (€ 0.47) |

</details>

### 6. Heatwave AC Adaptation — 10-Day Afternoon AC (+850 W, Days 21–30)

Partly cloudy 2.5 kWp-equivalent roof (`pv_4kwp_ew` + lower cloud_mean) with a 10-day heatwave adding +850 W AC from 12:00–17:30. Verifies `afternoon` block adapts in ~3–4 days.

- **Financials (30d):** No-battery bill `€ 16.54` → Dumb net `€ 5.90` → **VenusPilot net `€ 10.57`** (gross `€ 12.14`, VP advantage **`+4.67 €`**).
- **Heatwave attribution:** Total advantage `+4.67 €` = `+2.67 €` (partly-cloudy base) + **`+2.00 €`** (10-day AC heatwave); `afternoon` adapted in **4 days** (final `afternoon = 1071 W`, `night = 150 W`).
- **Switching & 13:15 jump:** `9.3` switches/day (`280` total, `5/30` immediate flips at 13:15). Zero anomalies.

<details>
<summary>Sample day trace (day 26, every 2 hours) — click to expand</summary>

| Time | Buy | Export | PV (W) | House+EV (W) | Mode | Battery (W) | SoC | Reason |
| :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :--- |
| 00:00 | € 0.196 | € 0.078 | 0 | 160 | `DISCHARGE` | -160 | 37% | Self-consumption — expensive quarter (€ 0.20/kWh) |
| 02:00 | € 0.198 | € 0.079 | 0 | 102 | `DISCHARGE` | -102 | 34% | Self-consumption — expensive quarter (€ 0.20/kWh) |
| 04:00 | € 0.213 | € 0.091 | 0 | 196 | `DISCHARGE` | -196 | 32% | Self-consumption — expensive quarter (€ 0.21/kWh) |
| 06:00 | € 0.193 | € 0.075 | 99 | 252 | `HOLD` | +0 | 29% | Hold — saving battery for pricier hours (€ 0.29) |
| 08:00 | € 0.215 | € 0.093 | 246 | 359 | `DISCHARGE` | -113 | 27% | Self-consumption — expensive quarter (€ 0.21/kWh) |
| 10:00 | € 0.195 | € 0.077 | 291 | 193 | `DISCHARGE` | +98 | 29% | Self-consumption — covering peak demand with solar (€ 0.19/kWh) |
| 12:00 | € 0.129 | € 0.022 | 392 | 1080 | `HOLD` | +0 | 26% | Hold — saving battery for pricier hours (€ 0.29) |
| 14:00 | € 0.121 | € 0.015 | 338 | 1041 | `CHARGE` | +800 | 51% | Negative EPEX price (€ 0.12/kWh) — charging |
| 16:00 | € 0.176 | € 0.061 | 369 | 1070 | `HOLD` | +0 | 57% | Hold — saving battery for pricier hours (€ 0.29) |
| 18:00 | € 0.269 | € 0.138 | 365 | 592 | `DISCHARGE` | -227 | 37% | Self-consumption — expensive quarter (€ 0.27/kWh) |
| 20:00 | € 0.263 | € 0.132 | 168 | 250 | `DISCHARGE` | -82 | 31% | Self-consumption — expensive quarter (€ 0.26/kWh) |
| 22:00 | € 0.204 | € 0.084 | 0 | 205 | `DISCHARGE` | -205 | 25% | Self-consumption — expensive quarter (€ 0.20/kWh) |

</details>

## 7. Practical Sizing & Configuration Conclusions

> [!IMPORTANT]
> On realistic Dutch 2025–2027 data, a single **800 W plug-in Marstek Venus E 3.0** paired with **solar PV** is the clear ROI sweet spot for 1-person, 2-person, and standard 4-person households. Upgrading to 2× unrestricted units pays back inside a 10-year LFP lifespan mainly for high-demand 4-person families with a heat pump or EV, or under steeper future EPEX volatility.

1. **1-Person Household (~1,710 kWh/yr):** Stick to **1× 800 W** (and only with solar PV for good payback). Lower `calibration.load_profile_blocks[0].min_w` to `80` in `config.yaml` so night standby calibrates accurately down to ~110 W.
2. **2-Person Household (~2,630 kWh/yr):** **1× 800 W** with 4 kWp PV gives the best payback (`~5–7 yr` gross cash); upgrading to 2,500 W adds modest cash savings that rarely recover a € 400 electrician fee unless you have high evening cooking/AC spikes.
3. **4-Person Family (~3,900 kWh/yr) / Heat Pump (~6,700+ kWh/yr):** **1× 800 W** achieves the fastest payback, while **2× Venus E (10.24 kWh)** delivers substantially higher annual savings with payback inside LFP calendar life when combined with a heat pump or 6+ kWp PV.
4. **Without Solar Panels:** VenusPilot turns a negative-return dumb battery into positive annual savings via winter/spring EPEX arbitrage, yet payback remains long (>10 yr) due to energy tax + VAT + ~19% RTE loss on every grid-charged kWh.
5. **Quick Free Wins in Real Deployment:** Disable the Marstek off-grid backup socket & Bluetooth (saves `€ 5/yr` in idle draw, and up to `~€ 18–20/yr` if the backup inverter otherwise stays active 24/7), keep `ev_block_grid_charging: false` if your fuse allows co-charging during cheap hours, and keep the default `degradation_eur_per_kwh: 0.02` + `min_arbitrage_margin_eur: 0.01` (or compare `0.02` vs `0.03` on your own live history via `cli.py regret --deg 0.03`).
