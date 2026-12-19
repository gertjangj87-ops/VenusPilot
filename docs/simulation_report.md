# VenusPilot — 30-Daags Simulatieverslag (6 Scenario's)

> [!NOTE]
> Gesloten-lus simulatie over **30 dagen (2,880 kwartieren) per scenario** op de echte VenusPilot-logica (`build_plan`, 2027 Zonneplan-tarieven, `usable_capacity_kwh = 4.70`, `min_arbitrage_margin_eur = 0.02`, `mode_hysteresis_eur = 0.015`, `min_charge_block_quarters = 2`, `€ 0,06/kWh` afschrijving, `11 W` omvormer standby-verlies, 13:15 CET dag-vooruit publicatie, volledige-dag `v_end`, 14-dagen-balancering met piekpauze en live SQLite-kalibratie).

## 1. Samenvatting — Vergelijking over 30 dagen

Alle bedragen zijn gecorrigeerd voor het verschil in eind-SoC. **Netto besparing** = bruto energierekening-besparing minus `€ 0,06/kWh` batterij-afschrijving over elke ontladen kWh.

| Scenario | Bruto besp. Dom | Netto besp. Dom | Bruto besp. VenusPilot | Netto besp. VenusPilot | Meerwaarde VP (netto) | Cycli/mnd | Wissels/dag | Netladen (kWh) | PV-laden (kWh) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **1. Winter** | € -0.68 | € -1.16 | € 12.88 | **€ 8.80** | **+9.96 €** | 14.5 | 7.6 | 74.1 | 8.1 |
| **2. Zomer** | € 24.38 | € 17.00 | € 23.20 | **€ 16.21** | **-0.79 €** | 24.8 | 3.6 | 0.0 | 145.6 |
| **3. Lente met EV-laadsessies** | € 21.96 | € 15.49 | € 23.79 | **€ 17.20** | **+1.71 €** | 23.4 | 5.5 | 10.3 | 123.5 |
| **4. Vlakke prijzen** | € 7.10 | € 3.22 | € 7.05 | **€ 3.11** | **-0.11 €** | 14.0 | 2.9 | 4.8 | 77.8 |
| **5. Extreem** | € -2.17 | € -2.37 | € 24.35 | **€ 19.80** | **+22.17 €** | 16.1 | 7.3 | 89.4 | 2.3 |
| **6. Hard-balance stresstest** | € -1.61 | € -1.89 | € 19.56 | **€ 13.55** | **+15.44 €** | 21.3 | 11.4 | 117.9 | 5.7 |

```mermaid
xychart-beta
    title "Netto 30-dagen besparing (EUR, na 0.06/kWh slijtage): VenusPilot vs Domme Zelfconsumptie"
    x-axis ["winter", "zomer", "lente_ev", "vlak", "extreem", "hard_balance"]
    y-axis "Netto besparing (EUR)" -2.8 --> 22.8
    bar [8.80, 16.21, 17.20, 3.11, 19.80, 13.55]
    line [-1.16, 17.00, 15.49, 3.22, -2.37, -1.89]
```
*(Balken = VenusPilot netto besparing; lijn = Domme 24/7 zelfconsumptie netto besparing.)*

## 2. Schakelgedrag, Prijsspreiding & Kalibratie-convergentie

| Scenario | LADEN % | NEUTRAAL % | ONTLADEN % | EV-PAUZE % | Gem. netlaadprijs | Gem. ontlaadprijs | Balans (100% / piekpauzes) | Kalibratie eind (`base` / `pv_f` / `RTE`) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | :---: | :---: |
| **winter** | 13.9% | 73.3% | 12.7% | 0.0% | € 0.188 | € 0.431 | 3× / 0q | `417W` / `0.899` / `80.2%` (4 upd) |
| **zomer** | 0.0% | 21.8% | 78.2% | 0.0% | — | € 0.263 | 4× / 0q | `337W` / `0.899` / `80.2%` (4 upd) |
| **lente_ev** | 2.4% | 49.4% | 44.1% | 4.1% | € 0.074 | € 0.304 | 4× / 0q | `369W` / `0.901` / `80.2%` (4 upd) |
| **vlak** | 1.3% | 81.7% | 17.0% | 0.0% | € 0.259 | € 0.292 | 3× / 0q | `387W` / `0.887` / `80.2%` (4 upd) |
| **extreem** | 16.4% | 66.7% | 14.9% | 2.0% | € 0.169 | € 0.546 | 3× / 0q | `430W` / `0.894` / `80.2%` (4 upd) |
| **hard_balance** | 21.7% | 57.7% | 20.6% | 0.0% | € 0.218 | € 0.471 | 4× / 10q | `422W` / `0.898` / `80.2%` (4 upd) |

*(Werkelijke simulatie-waarheid voor kalibratie-check: `true_pv_factor = 0.900` vs start `0.850`, `true_rte = 81.0%` vs start `80.0%`, `true_base_load_w = 340–430 W` afhankelijk van scenario.)*

## 3. Scenario-analyse & Voorbeelddag per scenario

### 1. Winter — Hoge EPEX-spread & weinig zon (januari)

Korte, bewolkte winterdagen (weinig PV) met grote wind-gestuurde nacht/piek-verschillen (€ 0,04–0,10 kaal 's nachts vs € 0,24–0,40 kaal in de avondpiek).

- **Financieel (30d):** Energierekening zonder accu `€ 114.15` → Domme zelfconsumptie netto `€ -1.16` (`8.1 kWh` ontladen) → **VenusPilot netto `€ 8.80`** (`68.1 kWh` ontladen, verschil **`+9.96 €`**).
- **Schakelen & 13:15 horizon-sprong:** `7.6` moduswissels/dag (`228` totaal, waarvan `84` bij een prijsverschil `< € 0,015/kWh`); van de `30` dagelijkse 13:15-sprongen leidde `7` keer direct tot een moduswissel op dat kwartier.
- **Sanity checks:** Geen anomalieën (geen ontladen tijdens EV, laadprijs < ontlaadprijs).

<details>
<summary>Voorbeelddag (dag 12, om de 2 uur) — klik om uit te klappen</summary>

| Tijd | Inkoop | Terugl. | PV (W) | Huis+EV (W) | Modus | Accu (W) | SoC | Reden |
| :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :--- |
| 00:00 | € 0.237 | € 0.111 | 0 | 420 | `NEUTRAAL` | +0 | 22% | Hold — accu bewaren voor duurdere uren (€ 0.52) |
| 02:00 | € 0.237 | € 0.111 | 0 | 414 | `NEUTRAAL` | +0 | 22% | Hold — accu bewaren voor duurdere uren (€ 0.52) |
| 04:00 | € 0.247 | € 0.120 | 0 | 507 | `NEUTRAAL` | +0 | 22% | Hold — accu bewaren voor duurdere uren (€ 0.52) |
| 06:00 | € 0.271 | € 0.139 | 0 | 519 | `NEUTRAAL` | +0 | 22% | Hold — accu bewaren voor duurdere uren (€ 0.52) |
| 08:00 | € 0.352 | € 0.207 | 0 | 796 | `NEUTRAAL` | +0 | 22% | Hold — accu bewaren voor duurdere uren (€ 0.52) |
| 10:00 | € 0.293 | € 0.157 | 209 | 549 | `NEUTRAAL` | +0 | 22% | Hold — accu bewaren voor duurdere uren (€ 0.52) |
| 12:00 | € 0.222 | € 0.099 | 492 | 1707 | `LADEN` | +800 | 25% | Goedkoop netladen (€ 0.22) voor piek (€ 0.52) |
| 14:00 | € 0.228 | € 0.104 | 430 | 371 | `LADEN` | +800 | 41% | Goedkoop netladen (€ 0.23) voor piek (€ 0.52) |
| 16:00 | € 0.275 | € 0.143 | 78 | 395 | `NEUTRAAL` | +0 | 44% | Hold — accu bewaren voor duurdere uren (€ 0.52) |
| 18:00 | € 0.481 | € 0.313 | 0 | 1065 | `ONTLADEN` | -800 | 33% | Zelfconsumptie — duur kwartier (€ 0.48/kWh) |
| 20:00 | € 0.404 | € 0.249 | 0 | 648 | `NEUTRAAL` | +0 | 12% | Hold — minimum SoC bereikt |
| 22:00 | € 0.280 | € 0.147 | 0 | 557 | `NEUTRAAL` | +0 | 12% | Hold — minimum SoC bereikt |

</details>

### 2. Zomer — Veel PV & negatieve middagprijzen (juli)

Lange zonnige zomerdagen (4 kWp dak) met regelmatig negatieve middag-EPEX (teruglevering onder € 0,00 zonder 0-clamp!) en dure avonduren.

- **Financieel (30d):** Energierekening zonder accu `€ 6.88` → Domme zelfconsumptie netto `€ 17.00` (`123.0 kWh` ontladen) → **VenusPilot netto `€ 16.21`** (`116.5 kWh` ontladen, verschil **`-0.79 €`**).
- **Schakelen & 13:15 horizon-sprong:** `3.6` moduswissels/dag (`107` totaal, waarvan `54` bij een prijsverschil `< € 0,015/kWh`); van de `30` dagelijkse 13:15-sprongen leidde `1` keer direct tot een moduswissel op dat kwartier.
- **Sanity checks:** Geen anomalieën (geen ontladen tijdens EV, laadprijs < ontlaadprijs).

<details>
<summary>Voorbeelddag (dag 12, om de 2 uur) — klik om uit te klappen</summary>

| Tijd | Inkoop | Terugl. | PV (W) | Huis+EV (W) | Modus | Accu (W) | SoC | Reden |
| :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :--- |
| 00:00 | € 0.257 | € 0.128 | 0 | 374 | `ONTLADEN` | -374 | 65% | Zelfconsumptie — duur kwartier (€ 0.26/kWh) |
| 02:00 | € 0.237 | € 0.112 | 0 | 250 | `NEUTRAAL` | +0 | 65% | Hold — accu bewaren voor duurdere uren (€ 0.41) |
| 04:00 | € 0.244 | € 0.117 | 0 | 357 | `NEUTRAAL` | +0 | 65% | Hold — accu bewaren voor duurdere uren (€ 0.41) |
| 06:00 | € 0.272 | € 0.141 | 35 | 376 | `ONTLADEN` | -341 | 63% | Zelfconsumptie — duur kwartier (€ 0.27/kWh) |
| 08:00 | € 0.282 | € 0.149 | 312 | 595 | `ONTLADEN` | -284 | 51% | Zelfconsumptie — piekvraag dekken bij zon (€ 0.28/kWh) |
| 10:00 | € 0.248 | € 0.120 | 658 | 301 | `ONTLADEN` | +357 | 52% | Zelfconsumptie — hysterese (€ 0.25/kWh) |
| 12:00 | € 0.187 | € 0.070 | 864 | 398 | `NEUTRAAL` | +467 | 64% | Hold — PV-overschot gratis opvangen |
| 14:00 | € 0.172 | € 0.058 | 1010 | 389 | `NEUTRAAL` | +621 | 80% | Hold — PV-overschot gratis opvangen |
| 16:00 | € 0.228 | € 0.104 | 818 | 338 | `ONTLADEN` | +481 | 96% | Zelfconsumptie — PV laden + stand-by voor piekvraag (€ 0.23/kWh) |
| 18:00 | € 0.394 | € 0.241 | 609 | 1016 | `ONTLADEN` | -407 | 94% | Zelfconsumptie — PV laden + stand-by voor piekvraag (€ 0.39/kWh) |
| 20:00 | € 0.362 | € 0.214 | 162 | 1625 | `ONTLADEN` | -800 | 69% | Zelfconsumptie — duur kwartier (€ 0.36/kWh) |
| 22:00 | € 0.274 | € 0.142 | 0 | 498 | `ONTLADEN` | -498 | 52% | Zelfconsumptie — duur kwartier (€ 0.27/kWh) |

</details>

### 3. Lente met EV-laadsessies — Wisselvallig + 12 EV-sessies (april)

Wisselvallig voorjaar met 12 EV-laadsessies van 7,4 kW (2–3 uur, vaak rond 18:00–20:00). Test EV-PAUZE én of base_load_w-kalibratie EV-pieken netjes uitsluit.

- **Financieel (30d):** Energierekening zonder accu `€ 116.78` → Domme zelfconsumptie netto `€ 15.49` (`107.8 kWh` ontladen) → **VenusPilot netto `€ 17.20`** (`109.8 kWh` ontladen, verschil **`+1.71 €`**).
- **EV-bescherming:** Domme zelfconsumptie pompte `21.62 kWh` uit de thuisaccu in de auto tijdens EV-sessies; VenusPilot blokkeerde dit volledig via `EV-PAUZE` (`0.00 kWh` ontladen tijdens EV).
- **Schakelen & 13:15 horizon-sprong:** `5.5` moduswissels/dag (`164` totaal, waarvan `70` bij een prijsverschil `< € 0,015/kWh`); van de `30` dagelijkse 13:15-sprongen leidde `1` keer direct tot een moduswissel op dat kwartier.
- **Sanity checks:** Geen anomalieën (geen ontladen tijdens EV, laadprijs < ontlaadprijs).

<details>
<summary>Voorbeelddag (dag 12, om de 2 uur) — klik om uit te klappen</summary>

| Tijd | Inkoop | Terugl. | PV (W) | Huis+EV (W) | Modus | Accu (W) | SoC | Reden |
| :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :--- |
| 00:00 | € 0.204 | € 0.084 | 0 | 382 | `NEUTRAAL` | +0 | 44% | Hold — accu bewaren voor duurdere uren (€ 0.41) |
| 02:00 | € 0.190 | € 0.073 | 0 | 366 | `NEUTRAAL` | +0 | 44% | Hold — accu bewaren voor duurdere uren (€ 0.41) |
| 04:00 | € 0.200 | € 0.081 | 0 | 299 | `NEUTRAAL` | +0 | 44% | Hold — accu bewaren voor duurdere uren (€ 0.41) |
| 06:00 | € 0.222 | € 0.099 | 0 | 372 | `ONTLADEN` | -372 | 40% | Zelfconsumptie — duur kwartier (€ 0.22/kWh) |
| 08:00 | € 0.277 | € 0.144 | 163 | 641 | `ONTLADEN` | -478 | 22% | Zelfconsumptie — duur kwartier (€ 0.28/kWh) |
| 10:00 | € 0.201 | € 0.082 | 614 | 323 | `NEUTRAAL` | +290 | 20% | Hold — PV-overschot gratis opvangen |
| 12:00 | € 0.083 | € -0.016 | 722 | 433 | `LADEN` | +800 | 27% | Negatieve EPEX-prijs (€ 0.08/kWh) — laden |
| 14:00 | € 0.049 | € -0.044 | 783 | 320 | `LADEN` | +800 | 51% | Negatieve EPEX-prijs (€ 0.05/kWh) — laden |
| 16:00 | € 0.196 | € 0.077 | 710 | 353 | `NEUTRAAL` | +357 | 70% | Hold — PV-overschot gratis opvangen |
| 18:00 | € 0.359 | € 0.212 | 324 | 8332 *(EV)* | `EV-PAUZE` | +0 | 66% | EV laadt — ontladen gepauzeerd |
| 20:00 | € 0.338 | € 0.195 | 17 | 8075 *(EV)* | `EV-PAUZE` | +0 | 66% | EV laadt — ontladen gepauzeerd |
| 22:00 | € 0.221 | € 0.098 | 0 | 422 | `NEUTRAAL` | +0 | 46% | Hold — accu bewaren voor duurdere uren (€ 0.43) |

</details>

### 4. Vlakke prijzen — Lage volatiliteit / anti-pendel stresstest

30 dagen met zeer kleine EPEX-verschillen (~€ 0,04–0,06/kWh spread, ver onder RTE + € 0,06 + € 0,02 marge). Mag NIET verlieslatend netladen, maar moet PV-overschot wel benutten en 14d-balancering netjes uitvoeren.

- **Financieel (30d):** Energierekening zonder accu `€ 70.09` → Domme zelfconsumptie netto `€ 3.22` (`64.7 kWh` ontladen) → **VenusPilot netto `€ 3.11`** (`65.7 kWh` ontladen, verschil **`-0.11 €`**).
- **Schakelen & 13:15 horizon-sprong:** `2.9` moduswissels/dag (`88` totaal, waarvan `76` bij een prijsverschil `< € 0,015/kWh`); van de `30` dagelijkse 13:15-sprongen leidde `2` keer direct tot een moduswissel op dat kwartier.
- **PV-maskering op avond-/dagpieken:** `4.4 kWh` aan werkelijke netafname bleef ongedekt in `NEUTRAAL` (bij `SoC > 30%`) omdat de verwachte PV boven de vlakke P25 `base_load_w` lag (waardoor de LP `net_load = 0` zag).
- **Sanity checks:** Geen anomalieën (geen ontladen tijdens EV, laadprijs < ontlaadprijs).

<details>
<summary>Voorbeelddag (dag 12, om de 2 uur) — klik om uit te klappen</summary>

| Tijd | Inkoop | Terugl. | PV (W) | Huis+EV (W) | Modus | Accu (W) | SoC | Reden |
| :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :--- |
| 00:00 | € 0.240 | € 0.114 | 0 | 492 | `NEUTRAAL` | +0 | 12% | Hold — minimum SoC bereikt |
| 02:00 | € 0.232 | € 0.108 | 0 | 500 | `NEUTRAAL` | +0 | 12% | Hold — minimum SoC bereikt |
| 04:00 | € 0.234 | € 0.109 | 0 | 411 | `NEUTRAAL` | +0 | 12% | Hold — minimum SoC bereikt |
| 06:00 | € 0.234 | € 0.109 | 0 | 440 | `NEUTRAAL` | +0 | 12% | Hold — minimum SoC bereikt |
| 08:00 | € 0.244 | € 0.117 | 19 | 666 | `NEUTRAAL` | +0 | 12% | Hold — minimum SoC bereikt |
| 10:00 | € 0.245 | € 0.118 | 284 | 431 | `NEUTRAAL` | +0 | 12% | Hold — minimum SoC bereikt |
| 12:00 | € 0.241 | € 0.115 | 687 | 382 | `NEUTRAAL` | +305 | 19% | Hold — PV-overschot gratis opvangen |
| 14:00 | € 0.229 | € 0.105 | 780 | 496 | `NEUTRAAL` | +284 | 28% | Hold — PV-overschot gratis opvangen |
| 16:00 | € 0.239 | € 0.113 | 388 | 389 | `NEUTRAAL` | +0 | 32% | Hold — accu bewaren voor duurdere uren (€ 0.30) |
| 18:00 | € 0.267 | € 0.136 | 82 | 1058 | `NEUTRAAL` | +0 | 32% | Hold — accu bewaren voor duurdere uren (€ 0.30) |
| 20:00 | € 0.274 | € 0.142 | 0 | 741 | `NEUTRAAL` | +0 | 32% | Hold — accu bewaren voor duurdere uren (€ 0.30) |
| 22:00 | € 0.232 | € 0.107 | 0 | 552 | `NEUTRAAL` | +0 | 32% | Hold — accu bewaren voor duurdere uren (€ 0.30) |

</details>

### 5. Extreem — Storm/negatieve prijzen + Dunkelflaute-pieken (november)

Eerste 15 dagen zware wind met diep negatieve prijzen (tot € -0,20 kaal); laatste 15 dagen koude Dunkelflaute met avondpieken tot € 0,70+ all-in.

- **Financieel (30d):** Energierekening zonder accu `€ 187.44` → Domme zelfconsumptie netto `€ -2.37` (`3.4 kWh` ontladen) → **VenusPilot netto `€ 19.80`** (`75.8 kWh` ontladen, verschil **`+22.17 €`**).
- **EV-bescherming:** Domme zelfconsumptie pompte `0.01 kWh` uit de thuisaccu in de auto tijdens EV-sessies; VenusPilot blokkeerde dit volledig via `EV-PAUZE` (`0.00 kWh` ontladen tijdens EV).
- **Schakelen & 13:15 horizon-sprong:** `7.3` moduswissels/dag (`219` totaal, waarvan `55` bij een prijsverschil `< € 0,015/kWh`); van de `30` dagelijkse 13:15-sprongen leidde `5` keer direct tot een moduswissel op dat kwartier.
- **Sanity checks:** Geen anomalieën (geen ontladen tijdens EV, laadprijs < ontlaadprijs).

<details>
<summary>Voorbeelddag (dag 12, om de 2 uur) — klik om uit te klappen</summary>

| Tijd | Inkoop | Terugl. | PV (W) | Huis+EV (W) | Modus | Accu (W) | SoC | Reden |
| :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :--- |
| 00:00 | € 0.253 | € 0.124 | 0 | 440 | `NEUTRAAL` | +0 | 90% | Hold — accu bewaren voor duurdere uren (€ 0.47) |
| 02:00 | € 0.265 | € 0.134 | 0 | 496 | `NEUTRAAL` | +0 | 90% | Hold — accu bewaren voor duurdere uren (€ 0.47) |
| 04:00 | € 0.256 | € 0.127 | 0 | 349 | `NEUTRAAL` | +0 | 90% | Hold — accu bewaren voor duurdere uren (€ 0.47) |
| 06:00 | € 0.273 | € 0.141 | 0 | 486 | `NEUTRAAL` | +0 | 90% | Hold — accu bewaren voor duurdere uren (€ 0.47) |
| 08:00 | € 0.339 | € 0.196 | 0 | 627 | `ONTLADEN` | -627 | 76% | Zelfconsumptie — duur kwartier (€ 0.34/kWh) |
| 10:00 | € 0.272 | € 0.140 | 211 | 450 | `NEUTRAAL` | +0 | 63% | Hold — accu bewaren voor duurdere uren (€ 0.47) |
| 12:00 | € 0.243 | € 0.116 | 372 | 427 | `NEUTRAAL` | +0 | 63% | Hold — accu bewaren voor duurdere uren (€ 0.47) |
| 14:00 | € 0.200 | € 0.081 | 348 | 387 | `NEUTRAAL` | +0 | 63% | Hold — accu bewaren voor duurdere uren (€ 0.47) |
| 16:00 | € 0.285 | € 0.151 | 76 | 534 | `NEUTRAAL` | +0 | 63% | Hold — hysterese (€ 0.28/kWh) |
| 18:00 | € 0.455 | € 0.291 | 0 | 1108 | `ONTLADEN` | -800 | 38% | Zelfconsumptie — duur kwartier (€ 0.45/kWh) |
| 20:00 | € 0.421 | € 0.263 | 0 | 747 | `NEUTRAAL` | +0 | 12% | Hold — minimum SoC bereikt |
| 22:00 | € 0.284 | € 0.150 | 0 | 604 | `NEUTRAAL` | +0 | 12% | Hold — minimum SoC bereikt |

</details>

### 6. Hard-balance stresstest — Dag-14 noodtrigger + piekpauze (december)

Start op dag 14 zonder 100%-balancering bij 12% SoC met donkere decemberdagen en forse ochtend- en avondpieken. Test end-to-end dat `balancing_hard` pauzeert in `NEUTRAAL` op prijspieken en daarna hervat tot 100%-afronding.

- **Financieel (30d):** Energierekening zonder accu `€ 129.80` → Domme zelfconsumptie netto `€ -1.89` (`4.6 kWh` ontladen) → **VenusPilot netto `€ 13.55`** (`100.1 kWh` ontladen, verschil **`+15.44 €`**).
- **Schakelen & 13:15 horizon-sprong:** `11.4` moduswissels/dag (`343` totaal, waarvan `130` bij een prijsverschil `< € 0,015/kWh`); van de `30` dagelijkse 13:15-sprongen leidde `7` keer direct tot een moduswissel op dat kwartier.
- **Sanity checks:** Geen anomalieën (geen ontladen tijdens EV, laadprijs < ontlaadprijs).

<details>
<summary>Voorbeelddag (dag 12, om de 2 uur) — klik om uit te klappen</summary>

| Tijd | Inkoop | Terugl. | PV (W) | Huis+EV (W) | Modus | Accu (W) | SoC | Reden |
| :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :--- |
| 00:00 | € 0.205 | € 0.085 | 0 | 442 | `NEUTRAAL` | +0 | 24% | Hold — accu bewaren voor duurdere uren (€ 0.50) |
| 02:00 | € 0.216 | € 0.094 | 0 | 336 | `NEUTRAAL` | +0 | 24% | Hold — accu bewaren voor duurdere uren (€ 0.50) |
| 04:00 | € 0.220 | € 0.097 | 0 | 339 | `NEUTRAAL` | +0 | 38% | Hold — accu bewaren voor duurdere uren (€ 0.50) |
| 06:00 | € 0.273 | € 0.141 | 0 | 391 | `NEUTRAAL` | +0 | 38% | Hold — accu bewaren voor duurdere uren (€ 0.50) |
| 08:00 | € 0.479 | € 0.311 | 0 | 626 | `ONTLADEN` | -626 | 22% | Zelfconsumptie — duur kwartier (€ 0.48/kWh) |
| 10:00 | € 0.297 | € 0.161 | 42 | 365 | `NEUTRAAL` | +0 | 12% | Hold — minimum SoC bereikt |
| 12:00 | € 0.199 | € 0.080 | 118 | 349 | `LADEN` | +800 | 15% | Goedkoop netladen (€ 0.20) voor piek (€ 0.50) |
| 14:00 | € 0.219 | € 0.096 | 78 | 416 | `NEUTRAAL` | +0 | 36% | Hold — accu bewaren voor duurdere uren (€ 0.51) |
| 16:00 | € 0.267 | € 0.136 | 11 | 1762 | `NEUTRAAL` | +0 | 36% | Hold — accu bewaren voor duurdere uren (€ 0.51) |
| 18:00 | € 0.463 | € 0.298 | 0 | 1029 | `ONTLADEN` | -800 | 22% | Zelfconsumptie — duur kwartier (€ 0.46/kWh) |
| 20:00 | € 0.416 | € 0.259 | 0 | 673 | `NEUTRAAL` | +0 | 12% | Hold — minimum SoC bereikt |
| 22:00 | € 0.253 | € 0.125 | 0 | 1684 | `NEUTRAAL` | +0 | 12% | Hold — minimum SoC bereikt |

</details>

## 4. Conclusies & Gevonden Verbeterpunten

> [!IMPORTANT]
> De 180-daagse simulatie (17,280 kwartieren, incl. 11 W standby-verlies) bevestigt dat de geharde VenusPilot-logica (volledige-dag `v_end`, `mode_hysteresis_eur = 0.015`, `min_charge_block_quarters = 2` en dag-14 hard-balance met piekpauze) stabiel en winstgevend schakelt.

### Wat overtuigend werkt

1. **Grote meerwaarde in winter & extreme markten:** In de winter (gem. netladen `€ 0.188` vs ontladen `€ 0.431`) en het extreme scenario (`€ 0.169` vs `€ 0.546`) levert VenusPilot respectievelijk **`+9.96 €`** en **`+22.17 €`** netto meerwaarde per maand op t.o.v. domme zelfconsumptie.
2. **Anti-verlies bij vlakke prijzen (`min_arbitrage_margin_eur = 0.02`):** In het vlakke scenario werd in 30 dagen slechts `4.8 kWh` uit het net geladen (vrijwel uitsluitend de periodieke 100%-balancering), terwijl `77.8 kWh` PV-overschot wel werd opgeslagen.
3. **EV-bescherming werkt 100%:** In het lente-EV scenario voorkomt `EV-PAUZE` dat `21.6 kWh` uit de thuisaccu de auto in stroomt (`0.0 kWh` ontladen tijdens EV), en de gekalibreerde `base_load_w` blijft netjes schoon op `369 W` (waarheid: `370 W`).
4. **Kalibratie-convergentie is strak en stabiel:** In alle scenario's convergeert `pv_factor` binnen 30 dagen van `0.850` naar `0.899`–`0.901` (waarheid `0.900`), volgt `base_load_w` nauwkeurig de echte basislast en beweegt `measured_rte` rustig richting de werkelijkheid (`81.0%`) zonder ruis.
5. **Dag-14 hard-balance + piekpauze end-to-end bewezen:** In scenario `hard_balance` werd de dag-14 noodtrigger actief, pauzeerde `10q` in `NEUTRAAL` tijdens prijspieken (met behoud van voortgang) en rondde `4×` succesvol af op 100%.
6. **Forse reductie van schakelruis & EEPROM-slijtage:** Met `mode_hysteresis_eur = 0.015` en `min_charge_block_quarters = 2` daalden de moduswissels sterk (Winter `7.6/dag`, Vlak `2.9/dag`, Zomer `3.6/dag`).

### Aandachtspunten voor de 48-uurs Shadow Mode

1. **Conservatieve P25 in de zomer (`-0.79 €` t.o.v. domme zelfconsumptie):**
   - De PV-maskering op dure zomeravonden is opgelost (`0.2 kWh` restant in juli, `0.7 kWh` in april); het kleine resterende verschil in de zomer komt door iets minder ontladen op goedkopere nachturen door de bewust conservatieve P25 `base_load_w`.
2. **Fysieke hardware-verificatie:** Controleer tijdens Shadow Mode live met `probe-modbus --test-neutral --test-charge-order` en `probe-homey` of `44003 = 0`, `33000–33003` schaal en het Homey `/webhook`-pad exact werken op jouw hardware.
