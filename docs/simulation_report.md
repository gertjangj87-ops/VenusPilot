# VenusPilot — Comprehensive Simulation Report & Parameter Study

> [!NOTE]
> Closed-loop **Netherlands-focused** simulation across **57 scenarios** (**4,464 simulated days / ~428,544 real 15-minute LP solves**) exercising the actual VenusPilot domain code (`build_plan`, Dutch 2027 Zonneplan dynamic tariffs, 5-block load calibration, 13:15 CET day-ahead publication, full-day `v_end`, anti-chatter hysteresis, `EV_PAUSE`, and 14-day cell balancing). Annualized scenarios simulate 4 representative seasonal blocks (Jan, Apr, Jul, Oct × 21 days = 84 days/config) scaled to 365 days.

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
| **Battery Wear Cost (`c_deg`)** | `€ 0.06/kWh` discharged *(default)* | Sensitivity also tests `€ 0.00` (calendar-life view), `€ 0.03`, and `€ 0.10/kWh` |
| **Grid Arbitrage Margin (`m_arb`)** | `€ 0.02/kWh` on grid charge only | Prevents marginal grid-charging wear; PV storage remains at `c_deg` only |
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
| 1-Person | No PV | **1× 800 W** | € 66 | **€ 38** | € -14 | **+52 €** | 15.9 yr | 101 | 590 / 0 | — |
| 1-Person | No PV | **1× 2.5 kW** | € 112 | **€ 72** | € -14 | **+86 €** | 12.9 yr | 150 | 851 / 0 | — |
| 1-Person | No PV | **2× 5.0 kW** | € 136 | **€ 84** | € -27 | **+111 €** | 19.9 yr | 98 | 1163 / 0 | — |
| 1-Person | No PV | **3× 7.5 kW** | € 140 | **€ 83** | € -39 | **+122 €** | >25 yr | 70 | 1307 / 0 | — |
| 1-Person | 4 kWp S | **1× 800 W** | € 108 | **€ 68** | € 68 | **-0 €** | 9.7 yr | 143 | 20 / 848 | 20% → 43% |
| 1-Person | 4 kWp S | **1× 2.5 kW** | € 113 | **€ 71** | € 69 | **+2 €** | 12.8 yr | 159 | 10 / 906 | 20% → 45% |
| 1-Person | 4 kWp S | **2× 5.0 kW** | € 110 | **€ 67** | € 73 | **-6 €** | 24.5 yr | 81 | 52 / 951 | 20% → 46% |
| 1-Person | 4 kWp S | **3× 7.5 kW** | € 110 | **€ 66** | € 75 | **-9 €** | >25 yr | 54 | 64 / 1012 | 20% → 48% |
| 2-Person | No PV | **1× 800 W** | € 78 | **€ 45** | € -15 | **+59 €** | 13.5 yr | 116 | 683 / 0 | — |
| 2-Person | No PV | **1× 2.5 kW** | € 127 | **€ 82** | € -15 | **+97 €** | 11.4 yr | 167 | 959 / 0 | — |
| 2-Person | No PV | **2× 800 W** | € 112 | **€ 60** | € -29 | **+89 €** | 18.8 yr | 91 | 1068 / 0 | — |
| 2-Person | No PV | **2× 5.0 kW** | € 172 | **€ 109** | € -29 | **+139 €** | 15.7 yr | 117 | 1392 / 0 | — |
| 2-Person | No PV | **3× 800 W** | € 134 | **€ 70** | € -42 | **+111 €** | 23.5 yr | 76 | 1391 / 0 | — |
| 2-Person | No PV | **3× 7.5 kW** | € 186 | **€ 115** | € -42 | **+157 €** | 21.0 yr | 89 | 1636 / 0 | — |
| 2-Person | 4 kWp S | **1× 800 W** | € 155 | **€ 101** | € 94 | **+7 €** | 6.8 yr | 192 | 47 / 1095 | 27% → 56% |
| 2-Person | 4 kWp S | **1× 2.5 kW** | € 168 | **€ 108** | € 97 | **+12 €** | 8.6 yr | 222 | 50 / 1199 | 27% → 58% |
| 2-Person | 4 kWp S | **2× 800 W** | € 172 | **€ 109** | € 110 | **-1 €** | 12.2 yr | 112 | 121 / 1259 | 27% → 60% |
| 2-Person | 4 kWp S | **2× 5.0 kW** | € 169 | **€ 107** | € 107 | **+0 €** | 16.0 yr | 116 | 107 / 1269 | 27% → 60% |
| 2-Person | 4 kWp S | **3× 800 W** | € 174 | **€ 110** | € 116 | **-6 €** | 18.1 yr | 76 | 169 / 1311 | 27% → 62% |
| 2-Person | 4 kWp S | **3× 7.5 kW** | € 177 | **€ 112** | € 112 | **-0 €** | 22.1 yr | 80 | 135 / 1310 | 27% → 62% |
| 4-Person | No PV | **1× 800 W** | € 87 | **€ 49** | € -15 | **+65 €** | 12.1 yr | 132 | 783 / 0 | — |
| 4-Person | No PV | **1× 2.5 kW** | € 140 | **€ 88** | € -15 | **+103 €** | 10.3 yr | 197 | 1090 / 0 | — |
| 4-Person | No PV | **2× 5.0 kW** | € 192 | **€ 117** | € -30 | **+146 €** | 14.1 yr | 141 | 1612 / 0 | — |
| 4-Person | No PV | **3× 7.5 kW** | € 219 | **€ 134** | € -45 | **+179 €** | 17.8 yr | 107 | 1885 / 0 | — |
| 4-Person | 4 kWp S | **1× 800 W** | € 213 | **€ 147** | € 132 | **+14 €** | 4.9 yr | 237 | 101 / 1303 | 39% → 72% |
| 4-Person | 4 kWp S | **1× 2.5 kW** | € 238 | **€ 164** | € 139 | **+25 €** | 6.1 yr | 276 | 155 / 1404 | 39% → 74% |
| 4-Person | 4 kWp S | **2× 800 W** | € 259 | **€ 174** | € 160 | **+14 €** | 8.1 yr | 150 | 250 / 1556 | 39% → 78% |
| 4-Person | 4 kWp S | **2× 5.0 kW** | € 264 | **€ 179** | € 158 | **+21 €** | 10.2 yr | 159 | 284 / 1580 | 39% → 79% |
| 4-Person | 4 kWp S | **3× 800 W** | € 262 | **€ 173** | € 159 | **+14 €** | 12.0 yr | 106 | 370 / 1603 | 39% → 79% |
| 4-Person | 4 kWp S | **3× 7.5 kW** | € 270 | **€ 180** | € 157 | **+24 €** | 14.4 yr | 113 | 415 / 1615 | 39% → 80% |

### 3.1 Battery Scaling (800 W-Capped vs. Unrestricted) & Payback Analysis

![Battery Scaling and Simple Payback Period](charts/03_battery_scaling_payback.svg)

- **800 W plug-in vs. 2,500 W unrestricted (1 unit, 2p + 4 kWp PV):** Unrestricted 2.5 kW increases gross cash savings from `€ 155/yr` to `€ 168/yr` (`+13 €/yr`), because it captures cooking/appliance peaks above 800 W and charges faster in narrow negative-price troughs. However, once a `€ 400` dedicated 16 A circuit is included, simple payback shifts from **`6.8 yr`** to **`8.6 yr`** — the 800 W plug-in setup delivers the sharpest ROI per euro invested.
- **Diminishing returns & oversized banks at 2× and 3× batteries:** For a 2-person home with 4 kWp PV, gross savings grow from `€ 155/yr` (1× 800 W) → `€ 169/yr` (2× 5 kW) → `€ 177/yr` (3× 7.5 kW), while CapEx triples and idle draw grows from `8 W` to `24 W` (`~210 kWh/yr` standby overhead). On small/medium homes (`1p`/`2p`) with 2×–3× units + 4 kWp PV, dumb self-consumption actually ties or edges out VenusPilot by `€ 1–9/yr` because the 9–14 kWh bank already covers daily demand from solar alone while periodic 14-day 100% cell balancing must top up the larger bank from the grid during dark weeks. A **2nd battery** shines primarily for **4-person families** (`€ 213` → `€ 264/yr`, payback `10.2 yr`) or all-electric heat-pump households (Section 5); a **3rd battery** is rarely economical at 2026 Dutch residential loads.
- **Without solar panels (pure EPEX arbitrage):** Dumb self-consumption loses money (`€ -15/yr`, pure idle draw), while VenusPilot generates positive cash savings (`€ 78/yr` gross, `€ 45/yr` net on 1× 800 W for 2p). Still, pure arbitrage without PV has a much longer payback (`13.5 yr`) than PV-backed self-consumption (`6.8 yr`) because every grid-charged kWh pays energy tax + VAT (`€ 0.1265`) and loses ~19% to RTE.

## 4. Seasonal Breakdown (Winter, Spring, Summer, Autumn)

![Seasonal Breakdown — Savings and Charging Sources](charts/04_seasonal_breakdown.svg)

| Season (30d eq.) | 2p + 4 kWp PV: VP Net | Dumb Net | VP Adv. | PV / Grid Chg | 2p No PV: VP Net | Dumb Net | VP Adv. |
| :--- | ---: | ---: | ---: | :---: | ---: | ---: | ---: |
| **Winter** | € 6.64 | € 4.13 | **+2.51 €** | 49 / 12 kWh | € 0.73 | € -1.26 | **+1.99 €** |
| **Spring** | € 10.31 | € 10.41 | **-0.10 €** | 110 / 1 kWh | € 5.69 | € -1.17 | **+6.86 €** |
| **Summer** | € 3.59 | € 4.09 | **-0.50 €** | 78 / 0 kWh | € 6.54 | € -1.00 | **+7.54 €** |
| **Autumn** | € 12.60 | € 12.17 | **+0.43 €** | 124 / 2 kWh | € 1.71 | € -1.43 | **+3.14 €** |

## 5. Parameter Sensitivity Analysis (Other Relevant Factors)

Each row varies one real-world parameter relative to the reference baseline (**2-Person + 4 kWp South PV + 1× 800 W**, Gross `€ 155/yr`, Net `€ 101/yr`, `192` cycles/yr, Payback `6.8 yr`). *(Note: Heat-pump rows use a 4-person home + 4 kWp PV to represent a realistic Dutch all-electric family house.)*

![Parameter Sensitivity Tornado Chart](charts/05_parameter_sensitivity_tornado.svg)

| Sensitivity Scenario | Gross VP (€/yr) | Net VP (€/yr) | Δ Net vs. Base | Net Dumb (€/yr) | VP Adv. (€/yr) | Payback | Cycles/yr | Grid / PV Chg (kWh) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **Baseline (2p · 4 kWp S · 1× 800 W)** | € 155 | **€ 101** | 0 € | € 94 | +7 € | 6.8 yr | 192 | 47 / 1095 |
| 4p + Heat Pump (+2.8 MWh/yr, 2× 5 kW) | € 327 | **€ 224** | +123 € | € 162 | **+62 €** | 8.3 yr | 194 | 711 / 1513 |
| Wear cost € 0.00/kWh (calendar-life view) | € 162 | **€ 162** | +61 € | € 149 | **+13 €** | 6.5 yr | 206 | 108 / 1110 |
| 4p + Heat Pump (+2.8 MWh/yr, 1× 800 W) | € 212 | **€ 148** | +48 € | € 125 | **+24 €** | 4.9 yr | 227 | 179 / 1167 |
| EPEX High Volatility (1.5× spreads, 2028+) | € 197 | **€ 141** | +40 € | € 124 | **+17 €** | 5.3 yr | 199 | 97 / 1082 |
| Home-Office / Homelab (+150 W 24/7) | € 204 | **€ 138** | +37 € | € 119 | **+19 €** | 5.1 yr | 235 | 79 / 1285 |
| Fixed 2027 Tariff (€0.28 buy / €0.05 exp) | € 183 | **€ 132** | +31 € | € 141 | **-10 €** | 5.7 yr | 182 | 6 / 1074 |
| Wear cost € 0.03/kWh (lower wear hurdle) | € 159 | **€ 131** | +30 € | € 121 | **+9 €** | 6.6 yr | 199 | 74 / 1106 |
| Smart EV (night/midday, grid-chg allowed) | € 174 | **€ 116** | +15 € | € 102 | **+14 €** | 6.0 yr | 206 | 66 / 1144 |
| Smart EV (night/midday, grid-chg blocked) | € 173 | **€ 115** | +14 € | € 102 | **+14 €** | 6.1 yr | 206 | 62 / 1145 |
| Summer Air Conditioning (+850 W hot days) | € 167 | **€ 111** | +10 € | € 100 | **+10 €** | 6.3 yr | 198 | 51 / 1126 |
| Unscheduled Evening EV (17:30–19:30) | € 163 | **€ 108** | +8 € | € 129 | **-21 €** | 6.5 yr | 193 | 51 / 1098 |
| Higher Battery RTE (85% optimal load) | € 162 | **€ 106** | +5 € | € 98 | **+8 €** | 6.5 yr | 197 | 50 / 1063 |
| Arbitrage margin € 0.00/kWh (no buffer) | € 157 | **€ 102** | +1 € | € 94 | **+8 €** | 6.7 yr | 196 | 65 / 1096 |
| PV: 6 kWp South (35° roof) | € 158 | **€ 100** | -1 € | € 93 | **+7 €** | 6.6 yr | 206 | 18 / 1203 |
| Arbitrage margin € 0.05/kWh (strict) | € 154 | **€ 100** | -1 € | € 94 | **+6 €** | 6.8 yr | 192 | 39 / 1097 |
| PV: 8 kWp South (35° roof) | € 158 | **€ 98** | -3 € | € 92 | **+5 €** | 6.6 yr | 215 | 18 / 1256 |
| High Standby Draw (18 W off-grid port ON) | € 150 | **€ 96** | -5 € | € 88 | **+7 €** | 7.0 yr | 194 | 47 / 1093 |
| Lower Battery RTE (75% cold garage) | € 145 | **€ 92** | -8 € | € 85 | **+7 €** | 7.3 yr | 186 | 48 / 1141 |
| PV: 4 kWp East-West (15° roof) | € 128 | **€ 79** | -22 € | € 72 | **+8 €** | 8.2 yr | 171 | 65 / 954 |
| EPEX Low Volatility (0.6× spreads) | € 125 | **€ 71** | -30 € | € 69 | **+2 €** | 8.4 yr | 191 | 18 / 1104 |
| Wear cost € 0.10/kWh (conservative) | € 147 | **€ 62** | -39 € | € 57 | **+5 €** | 7.1 yr | 182 | 38 / 1042 |

### Key Sensitivity Insights

1. **Degradation hurdle (`€ 0.00` vs `€ 0.03` vs `€ 0.06` vs `€ 0.10/kWh`):** Because an LFP battery running `~192` cycles/yr often hits calendar age (~10–15 yr) before cycle exhaustion (6,000 cycles), lowering `degradation_eur_per_kwh` to `€ 0.03` raises gross cash bill savings from `€ 155/yr` to `€ 159/yr` (payback `6.6 yr`, `199` cycles/yr); setting `€ 0.00` pushes cash savings to `€ 162/yr` (`206` cycles/yr).
2. **EPEX volatility is the single biggest market lever:** Moving from low volatility (`0.6×`, Net `€ 71/yr`) to high 2028+ renewable volatility (`1.5×`, Net `€ 141/yr`, Gross `€ 197/yr`) dramatically expands both arbitrage and negative-price PV avoidance.
3. **Fixed 2027 contract vs. Dynamic 2027:** Under a flat `€ 0.28` buy / `€ 0.05` net export contract, pure PV self-consumption earns `€ 183/yr` gross (`€ 132/yr` net, payback `5.7 yr`). Notice that dumb 24/7 AstraMeter (`€ 141/yr`) actually beats the EPEX LP by `10 €/yr` on a flat tariff because with zero intraday spread, the LP's small `tie_breaker` slightly favors holding stored charge over immediate discharge. Takeaway: on a fixed flat contract, you do **not** need EPEX planning — run pure AstraMeter self-consumption.
4. **Smart EV vs. Evening EV & `ev_block_grid_charging`:** With **Smart EV** charging in cheap night/midday hours, VenusPilot beats dumb self-consumption by **`+14 €/yr`** (`EV_PAUSE` prevents draining the home battery during cheap hours), and keeping `ev_block_grid_charging: false` (`€ 116/yr`) slightly beats blocking (`€ 115/yr`) because the battery can co-charge in the same cheap slots. By contrast, if you plug in an **unscheduled EV right on the 18:00 price peak**, unconditionally blocking discharge via `EV_PAUSE` saves `178 kWh/yr` of battery discharge into the car, **but costs `21 €/yr`** (`€ 108` vs Dumb `€ 129/yr`) — because offsetting `800 W` of `€ 0.38/kWh` peak grid import is financially optimal whether the load is the oven or the EV! Use `EV_PAUSE` primarily for cheap/gray-hour EV sessions.
5. **Heat pump + multi-battery synergy:** A 4-person all-electric heat-pump home achieves `€ 212/yr` gross (payback `4.9 yr`) on 1× 800 W and **`€ 327/yr` gross** (`€ 224/yr` net, payback **`8.3 yr`**) on 2× unrestricted Venus E (10.24 kWh / 5 kW), because winter heat-pump demand absorbs every stored kWh during peak tariff hours.
6. **East-West PV & Standby Hygiene:** A `4 kWp East-West` roof yields slightly lower battery savings (`€ 79/yr`) simply because more solar is already consumed directly without needing storage (`35%` vs `27%` direct self-consumption). Higher idle standby (`18 W` vs `8 W`) costs **`€ 5/yr`** during idle quarters alone (and up to `~€ 18–20/yr` if an active backup/off-grid inverter draws `+10 W` continuously 24/7).

## 6. 30-Day Stress Tests, Calibration Convergence & 15-Minute Dispatch Traces

To verify closed-loop controller safety and live SQLite calibration convergence from cold defaults (`pv_factor = 0.850` vs truth `0.900`, `RTE = 80.0%` vs truth `81.0%`), all 6 stress tests start cold:

![15-Minute Dispatch Traces — Winter Arbitrage vs Summer Negative-Price Solar](charts/06_typical_24h_dispatch.svg)

| Stress Scenario (30d) | Net Dumb | Net VP | VP Adv. | Switches/day | CHARGE / HOLD / DIS / EV | Balance (100% / pauses) | Converged (`night` / `pv_f` / `RTE`) |
| :--- | ---: | ---: | ---: | ---: | :---: | :---: | :---: |
| **1. Winter** | € 4.64 | **€ 7.15** | **+2.51 €** | 3.6 | 2.0% / 81.0% / 17.0% / 0.0% | 4x / 0q | `201W` / `0.905` / `80.1%` |
| **2. Summer** | € 4.02 | **€ 3.62** | **-0.39 €** | 2.8 | <0.1% / 8.6% / 91.3% / 0.0% | 4x / 0q | `151W` / `0.894` / `80.2%` |
| **3. Flat Market** | € 5.44 | **€ 5.50** | **+0.06 €** | 5.0 | 0.5% / 48.5% / 51.0% / 0.0% | 3x / 0q | `172W` / `0.899` / `80.2%` |
| **4. Extreme** | € 7.25 | **€ 20.71** | **+13.46 €** | 7.5 | 11.2% / 60.9% / 25.9% / 2.0% | 4x / 0q | `192W` / `0.906` / `80.2%` |
| **5. Day-14 Hard-Balance Stress Test** | € 2.45 | **€ 10.90** | **+8.45 €** | 9.0 | 13.8% / 63.6% / 22.5% / 0.0% | 4x / 10q | `198W` / `0.886` / `80.2%` |
| **6. Heatwave AC Adaptation** | € 3.65 | **€ 5.77** | **+2.12 €** | 5.1 | 3.0% / 33.3% / 63.7% / 0.0% | 4x / 0q | `151W` / `0.892` / `80.2%` |

### 1. Winter — Calibrated January (2p + 4 kWp, cold-start calibration)

Realistic January mix of windy low-spread days, normal winter days, and cold evening peaks (~110 kWh PV). Cold-starts calibration from defaults to verify live convergence.

- **Financials (30d):** No-battery bill `€ 48.38` → Dumb net `€ 4.64` → **VenusPilot net `€ 7.15`** (gross `€ 10.16`, VP advantage **`+2.51 €`**).
- **Switching & 13:15 jump:** `3.6` switches/day (`108` total, `4/30` immediate flips at 13:15). Zero anomalies.

<details>
<summary>Sample day trace (day 24, every 2 hours) — click to expand</summary>

| Time | Buy | Export | PV (W) | House+EV (W) | Mode | Battery (W) | SoC | Reason |
| :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :--- |
| 00:00 | € 0.234 | € 0.109 | 0 | 168 | `HOLD` | +0 | 26% | Hold — saving battery for pricier hours (€ 0.46) |
| 02:00 | € 0.253 | € 0.124 | 0 | 245 | `HOLD` | +0 | 26% | Hold — saving battery for pricier hours (€ 0.46) |
| 04:00 | € 0.245 | € 0.118 | 0 | 196 | `HOLD` | +0 | 26% | Hold — saving battery for pricier hours (€ 0.46) |
| 06:00 | € 0.260 | € 0.131 | 0 | 261 | `HOLD` | +0 | 26% | Hold — saving battery for pricier hours (€ 0.46) |
| 08:00 | € 0.370 | € 0.221 | 0 | 356 | `DISCHARGE` | -356 | 25% | Self-consumption — expensive quarter (€ 0.37/kWh) |
| 10:00 | € 0.280 | € 0.147 | 232 | 140 | `HOLD` | +93 | 20% | Hold — saving battery for pricier hours (€ 0.46) |
| 12:00 | € 0.237 | € 0.111 | 706 | 158 | `HOLD` | +548 | 30% | Hold — absorbing free PV surplus |
| 14:00 | € 0.213 | € 0.092 | 500 | 154 | `HOLD` | +346 | 46% | Hold — absorbing free PV surplus |
| 16:00 | € 0.280 | € 0.147 | 120 | 255 | `HOLD` | +0 | 50% | Hold — saving battery for pricier hours (€ 0.46) |
| 18:00 | € 0.433 | € 0.274 | 0 | 718 | `DISCHARGE` | -718 | 38% | Self-consumption — expensive quarter (€ 0.43/kWh) |
| 20:00 | € 0.400 | € 0.246 | 0 | 352 | `DISCHARGE` | -352 | 19% | Self-consumption — expensive quarter (€ 0.40/kWh) |
| 22:00 | € 0.255 | € 0.127 | 0 | 1412 | `HOLD` | +0 | 12% | Hold — minimum SoC reached |

</details>

### 2. Summer — Calibrated July & Negative Midday EPEX (2p + 4 kWp)

Realistic Dutch July PV (~495 kWh/mo) with weekend/sunny negative midday EPEX troughs (no zero-clamp on export) and evening self-consumption.

- **Financials (30d):** No-battery bill `€ -5.31` → Dumb net `€ 4.02` → **VenusPilot net `€ 3.62`** (gross `€ 7.17`, VP advantage **`-0.39 €`**).
- **Switching & 13:15 jump:** `2.8` switches/day (`84` total, `2/30` immediate flips at 13:15). Zero anomalies.

<details>
<summary>Sample day trace (day 13, every 2 hours) — click to expand</summary>

| Time | Buy | Export | PV (W) | House+EV (W) | Mode | Battery (W) | SoC | Reason |
| :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :--- |
| 00:00 | € 0.218 | € 0.095 | 0 | 100 | `DISCHARGE` | -100 | 78% | Self-consumption — expensive quarter (€ 0.22/kWh) |
| 02:00 | € 0.212 | € 0.090 | 0 | 158 | `DISCHARGE` | -158 | 72% | Self-consumption — expensive quarter (€ 0.21/kWh) |
| 04:00 | € 0.212 | € 0.091 | 0 | 194 | `DISCHARGE` | -194 | 66% | Self-consumption — expensive quarter (€ 0.21/kWh) |
| 06:00 | € 0.211 | € 0.090 | 65 | 158 | `DISCHARGE` | -93 | 61% | Self-consumption — covering peak demand with solar (€ 0.21/kWh) |
| 08:00 | € 0.226 | € 0.102 | 497 | 103 | `DISCHARGE` | +394 | 65% | Self-consumption — PV charging + standby for peak demand (€ 0.23/kWh) |
| 10:00 | € 0.185 | € 0.068 | 988 | 285 | `HOLD` | +704 | 79% | Hold — saving battery for pricier hours (€ 0.31) |
| 12:00 | € 0.083 | € -0.016 | 1330 | 246 | `DISCHARGE` | +117 | 100% | Self-consumption — PV charging + standby for peak demand (€ 0.08/kWh) |
| 14:00 | € 0.024 | € -0.065 | 1278 | 249 | `DISCHARGE` | +0 | 100% | Self-consumption — PV charging + standby for peak demand (€ 0.02/kWh) |
| 16:00 | € 0.171 | € 0.057 | 1099 | 257 | `DISCHARGE` | +0 | 100% | Self-consumption — PV charging + standby for peak demand (€ 0.17/kWh) |
| 18:00 | € 0.304 | € 0.167 | 698 | 496 | `DISCHARGE` | +0 | 100% | Self-consumption — PV charging + standby for peak demand (€ 0.30/kWh) |
| 20:00 | € 0.300 | € 0.163 | 280 | 288 | `DISCHARGE` | -8 | 100% | Self-consumption — expensive quarter (€ 0.30/kWh) |
| 22:00 | € 0.220 | € 0.097 | 0 | 226 | `DISCHARGE` | -226 | 92% | Self-consumption — expensive quarter (€ 0.22/kWh) |

</details>

### 3. Flat Market — Anti-Chatter & No Unprofitable Grid Charging (October)

30 days of suppressed EPEX spreads (~€ 0.04–0.06/kWh, well below RTE + € 0.06 + € 0.02). Verifies VenusPilot avoids losing grid-charge cycles while keeping mode switches low.

- **Financials (30d):** No-battery bill `€ 22.01` → Dumb net `€ 5.44` → **VenusPilot net `€ 5.50`** (gross `€ 11.06`, VP advantage **`+0.06 €`**).
- **Switching & 13:15 jump:** `5.0` switches/day (`149` total, `2/30` immediate flips at 13:15). Zero anomalies.

<details>
<summary>Sample day trace (day 12, every 2 hours) — click to expand</summary>

| Time | Buy | Export | PV (W) | House+EV (W) | Mode | Battery (W) | SoC | Reason |
| :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :--- |
| 00:00 | € 0.248 | € 0.121 | 0 | 157 | `HOLD` | +0 | 56% | Hold — saving battery for pricier hours (€ 0.30) |
| 02:00 | € 0.249 | € 0.122 | 0 | 170 | `HOLD` | +0 | 56% | Hold — saving battery for pricier hours (€ 0.30) |
| 04:00 | € 0.251 | € 0.123 | 0 | 119 | `HOLD` | +0 | 56% | Hold — saving battery for pricier hours (€ 0.30) |
| 06:00 | € 0.242 | € 0.115 | 0 | 222 | `HOLD` | +0 | 56% | Hold — saving battery for pricier hours (€ 0.30) |
| 08:00 | € 0.273 | € 0.141 | 29 | 340 | `HOLD` | +0 | 56% | Hold — saving battery for pricier hours (€ 0.30) |
| 10:00 | € 0.265 | € 0.134 | 492 | 95 | `HOLD` | +398 | 59% | Hold — hysteresis (€ 0.26/kWh) |
| 12:00 | € 0.248 | € 0.120 | 754 | 214 | `HOLD` | +540 | 74% | Hold — absorbing free PV surplus |
| 14:00 | € 0.242 | € 0.116 | 869 | 1610 | `HOLD` | +0 | 82% | Hold — absorbing free PV surplus |
| 16:00 | € 0.248 | € 0.121 | 563 | 166 | `HOLD` | +397 | 91% | Hold — absorbing free PV surplus |
| 18:00 | € 0.278 | € 0.146 | 68 | 620 | `DISCHARGE` | -552 | 87% | Self-consumption — expensive quarter (€ 0.28/kWh) |
| 20:00 | € 0.285 | € 0.151 | 0 | 386 | `DISCHARGE` | -386 | 69% | Self-consumption — expensive quarter (€ 0.28/kWh) |
| 22:00 | € 0.259 | € 0.129 | 0 | 1315 | `DISCHARGE` | -800 | 50% | Self-consumption — expensive quarter (€ 0.26/kWh) |

</details>

### 4. Extreme — Autumn Storm (Negative) + Cold Dunkelflaute + EV (November)

First 15 days heavy North Sea windstorms (spot down to € -0.18 bare); last 15 days cold Dunkelflaute with evening peaks above € 0.65 all-in, plus 6 unscheduled evening EV sessions.

- **Financials (30d):** No-battery bill `€ 117.20` → Dumb net `€ 7.25` → **VenusPilot net `€ 20.71`** (gross `€ 25.02`, VP advantage **`+13.46 €`**).
- **EV protection:** Dumb drained `1.98 kWh` into the EV; VenusPilot blocked it completely (`0.00 kWh`).
- **Switching & 13:15 jump:** `7.5` switches/day (`224` total, `8/30` immediate flips at 13:15). Zero anomalies.

<details>
<summary>Sample day trace (day 17, every 2 hours) — click to expand</summary>

| Time | Buy | Export | PV (W) | House+EV (W) | Mode | Battery (W) | SoC | Reason |
| :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :--- |
| 00:00 | € 0.361 | € 0.214 | 0 | 168 | `HOLD` | +0 | 77% | Hold — saving battery for pricier hours (€ 0.84) |
| 02:00 | € 0.362 | € 0.215 | 0 | 124 | `HOLD` | +0 | 77% | Hold — saving battery for pricier hours (€ 0.84) |
| 04:00 | € 0.377 | € 0.227 | 0 | 200 | `HOLD` | +0 | 77% | Hold — saving battery for pricier hours (€ 0.84) |
| 06:00 | € 0.376 | € 0.226 | 0 | 95 | `HOLD` | +0 | 77% | Hold — saving battery for pricier hours (€ 0.84) |
| 08:00 | € 0.452 | € 0.289 | 0 | 382 | `DISCHARGE` | -382 | 75% | Self-consumption — expensive quarter (€ 0.45/kWh) |
| 10:00 | € 0.396 | € 0.243 | 249 | 168 | `HOLD` | +80 | 70% | Hold — saving battery for pricier hours (€ 0.84) |
| 12:00 | € 0.326 | € 0.185 | 458 | 281 | `HOLD` | +177 | 76% | Hold — saving battery for pricier hours (€ 0.84) |
| 14:00 | € 0.343 | € 0.199 | 447 | 1402 | `CHARGE` | +350 | 92% | Cheap grid charge (€ 0.34) for peak (€ 0.86) |
| 16:00 | € 0.449 | € 0.286 | 96 | 267 | `HOLD` | +0 | 98% | Hold — saving battery for pricier hours (€ 0.86) |
| 18:00 | € 0.749 | € 0.534 | 0 | 683 | `DISCHARGE` | -683 | 85% | Self-consumption — expensive quarter (€ 0.75/kWh) |
| 20:00 | € 0.678 | € 0.476 | 0 | 1356 | `DISCHARGE` | -800 | 62% | Self-consumption — expensive quarter (€ 0.68/kWh) |
| 22:00 | € 0.397 | € 0.243 | 0 | 268 | `HOLD` | +0 | 52% | Hold — saving battery for pricier hours (€ 0.86) |

</details>

### 5. Day-14 Hard-Balance Stress Test — Peak Pause & Resume (December)

Starts at day 14 since last full balance (12% SoC) in dark December with sharp morning and evening peaks. Verifies `balancing_hard` pauses in `HOLD` on price peaks and finishes at 100%.

- **Financials (30d):** No-battery bill `€ 65.98` → Dumb net `€ 2.45` → **VenusPilot net `€ 10.90`** (gross `€ 15.36`, VP advantage **`+8.45 €`**).
- **Switching & 13:15 jump:** `9.0` switches/day (`270` total, `9/30` immediate flips at 13:15). Zero anomalies.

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
| 12:00 | € 0.210 | € 0.089 | 704 | 177 | `DISCHARGE` | +0 | 100% | Self-consumption — PV charging + standby for peak demand (€ 0.21/kWh) |
| 14:00 | € 0.201 | € 0.082 | 643 | 1445 | `DISCHARGE` | -800 | 93% | Self-consumption — PV charging + standby for peak demand (€ 0.20/kWh) |
| 16:00 | € 0.247 | € 0.119 | 94 | 170 | `HOLD` | +0 | 94% | Hold — saving battery for pricier hours (€ 0.47) |
| 18:00 | € 0.417 | € 0.260 | 0 | 698 | `DISCHARGE` | -698 | 80% | Self-consumption — expensive quarter (€ 0.42/kWh) |
| 20:00 | € 0.385 | € 0.233 | 0 | 476 | `DISCHARGE` | -476 | 59% | Self-consumption — expensive quarter (€ 0.38/kWh) |
| 22:00 | € 0.242 | € 0.115 | 0 | 299 | `HOLD` | +0 | 52% | Hold — saving battery for pricier hours (€ 0.47) |

</details>

### 6. Heatwave AC Adaptation — 10-Day Afternoon AC (+850 W, Days 21–30)

Partly cloudy 2.5 kWp-equivalent roof (`pv_4kwp_ew` + lower cloud_mean) with a 10-day heatwave adding +850 W AC from 12:00–17:30. Verifies `afternoon` block adapts in ~3–4 days.

- **Financials (30d):** No-battery bill `€ 16.54` → Dumb net `€ 3.65` → **VenusPilot net `€ 5.77`** (gross `€ 9.37`, VP advantage **`+2.12 €`**).
- **Heatwave attribution:** Total advantage `+2.12 €` = `+0.19 €` (partly-cloudy base) + **`+1.93 €`** (10-day AC heatwave); `afternoon` adapted in **4 days** (final `afternoon = 1030 W`, `night = 151 W`).
- **Switching & 13:15 jump:** `5.1` switches/day (`153` total, `5/30` immediate flips at 13:15). Zero anomalies.

<details>
<summary>Sample day trace (day 26, every 2 hours) — click to expand</summary>

| Time | Buy | Export | PV (W) | House+EV (W) | Mode | Battery (W) | SoC | Reason |
| :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :--- |
| 00:00 | € 0.196 | € 0.078 | 0 | 160 | `HOLD` | +0 | 48% | Hold — saving battery for pricier hours (€ 0.29) |
| 02:00 | € 0.198 | € 0.079 | 0 | 102 | `HOLD` | +0 | 48% | Hold — saving battery for pricier hours (€ 0.29) |
| 04:00 | € 0.213 | € 0.091 | 0 | 196 | `HOLD` | +0 | 48% | Hold — hysteresis (€ 0.21/kWh) |
| 06:00 | € 0.193 | € 0.075 | 99 | 252 | `HOLD` | +0 | 48% | Hold — saving battery for pricier hours (€ 0.29) |
| 08:00 | € 0.215 | € 0.093 | 246 | 359 | `HOLD` | +0 | 48% | Hold — hysteresis (€ 0.21/kWh) |
| 10:00 | € 0.195 | € 0.077 | 291 | 193 | `DISCHARGE` | +98 | 50% | Self-consumption — hysteresis (€ 0.19/kWh) |
| 12:00 | € 0.129 | € 0.022 | 392 | 1080 | `HOLD` | +0 | 47% | Hold — saving battery for pricier hours (€ 0.29) |
| 14:00 | € 0.121 | € 0.015 | 338 | 1041 | `HOLD` | +0 | 47% | Hold — saving battery for pricier hours (€ 0.29) |
| 16:00 | € 0.176 | € 0.061 | 369 | 1070 | `HOLD` | +0 | 47% | Hold — saving battery for pricier hours (€ 0.29) |
| 18:00 | € 0.269 | € 0.138 | 365 | 592 | `DISCHARGE` | -227 | 34% | Self-consumption — expensive quarter (€ 0.27/kWh) |
| 20:00 | € 0.263 | € 0.132 | 168 | 250 | `DISCHARGE` | -82 | 27% | Self-consumption — expensive quarter (€ 0.26/kWh) |
| 22:00 | € 0.204 | € 0.084 | 0 | 205 | `DISCHARGE` | -205 | 21% | Self-consumption — expensive quarter (€ 0.20/kWh) |

</details>

## 7. Practical Sizing & Configuration Conclusions

> [!IMPORTANT]
> On realistic Dutch 2025–2027 data, a single **800 W plug-in Marstek Venus E 3.0** paired with **solar PV** is the clear ROI sweet spot for 1-person, 2-person, and standard 4-person households. Upgrading to 2× unrestricted units pays back inside a 10-year LFP lifespan mainly for high-demand 4-person families with a heat pump or EV, or under steeper future EPEX volatility.

1. **1-Person Household (~1,710 kWh/yr):** Stick to **1× 800 W** (and only with solar PV for good payback). Lower `calibration.load_profile_blocks[0].min_w` to `80` in `config.yaml` so night standby calibrates accurately down to ~110 W.
2. **2-Person Household (~2,630 kWh/yr):** **1× 800 W** with 4 kWp PV gives the best payback (`~5–7 yr` gross cash); upgrading to 2,500 W adds modest cash savings that rarely recover a € 400 electrician fee unless you have high evening cooking/AC spikes.
3. **4-Person Family (~3,900 kWh/yr) / Heat Pump (~6,700+ kWh/yr):** **1× 800 W** achieves the fastest payback, while **2× Venus E (10.24 kWh)** delivers substantially higher annual savings with payback inside LFP calendar life when combined with a heat pump or 6+ kWp PV.
4. **Without Solar Panels:** VenusPilot turns a negative-return dumb battery into positive annual savings via winter/spring EPEX arbitrage, yet payback remains long (>10 yr) due to energy tax + VAT + ~19% RTE loss on every grid-charged kWh.
5. **Quick Free Wins in Real Deployment:** Disable the Marstek off-grid backup socket & Bluetooth (saves `€ 5/yr` in idle draw, and up to `~€ 18–20/yr` if the backup inverter otherwise stays active 24/7), keep `ev_block_grid_charging: false` if your fuse allows co-charging during cheap hours, and consider lowering `degradation_eur_per_kwh` to `0.03` once live if you treat LFP aging as calendar-limited.
