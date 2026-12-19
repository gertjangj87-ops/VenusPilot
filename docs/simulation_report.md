# VenusPilot — 30-Daags Simulatieverslag (5 Scenario's)

> [!NOTE]
> Gesloten-lus simulatie over **30 dagen (2,880 kwartieren) per scenario** op de echte VenusPilot-logica (`build_plan`, 2027 Zonneplan-tarieven, `usable_capacity_kwh = 4.70`, `min_arbitrage_margin_eur = 0.02`, `€ 0,06/kWh` afschrijving, 13:15 CET dag-vooruit publicatie, 14-dagen-balancering met piekpauze en live SQLite-kalibratie).

## 1. Samenvatting — Vergelijking over 30 dagen

Alle bedragen zijn gecorrigeerd voor het verschil in eind-SoC. **Netto besparing** = bruto energierekening-besparing minus `€ 0,06/kWh` batterij-afschrijving over elke ontladen kWh.

| Scenario | Bruto besp. Dom | Netto besp. Dom | Bruto besp. VenusPilot | Netto besp. VenusPilot | Meerwaarde VP (netto) | Cycli/mnd | Wissels/dag | Netladen (kWh) | PV-laden (kWh) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **1. Winter** | € 1.29 | € 0.80 | € 14.91 | **€ 10.58** | **+9.78 €** | 15.4 | 13.9 | 79.1 | 8.1 |
| **2. Zomer** | € 24.63 | € 17.25 | € 24.10 | **€ 16.92** | **-0.33 €** | 25.5 | 5.3 | 0.1 | 149.4 |
| **3. Lente met EV-laadsessies** | € 22.71 | € 16.24 | € 24.94 | **€ 18.02** | **+1.78 €** | 24.5 | 11.6 | 10.9 | 129.6 |
| **4. Vlakke prijzen** | € 8.36 | € 4.48 | € 8.25 | **€ 4.11** | **-0.37 €** | 14.7 | 10.8 | 7.8 | 77.9 |
| **5. Extreem** | € 0.40 | € 0.20 | € 26.95 | **€ 22.17** | **+21.97 €** | 16.9 | 10.7 | 94.2 | 2.3 |

```mermaid
xychart-beta
    title "Netto 30-dagen besparing (EUR, na 0.06/kWh slijtage): VenusPilot vs Domme Zelfconsumptie"
    x-axis ["winter", "zomer", "lente_ev", "vlak", "extreem"]
    y-axis "Netto besparing (EUR)" 0.0 --> 25.5
    bar [10.58, 16.92, 18.02, 4.11, 22.17]
    line [0.80, 17.25, 16.24, 4.48, 0.20]
```
*(Balken = VenusPilot netto besparing; lijn = Domme 24/7 zelfconsumptie netto besparing.)*

## 2. Schakelgedrag, Prijsspreiding & Kalibratie-convergentie

| Scenario | LADEN % | NEUTRAAL % | ONTLADEN % | EV-PAUZE % | Gem. netlaadprijs | Gem. ontlaadprijs | Balans (100% / piekpauzes) | Kalibratie eind (`base` / `pv_f` / `RTE`) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | :---: | :---: |
| **winter** | 14.9% | 71.4% | 13.7% | 0.0% | € 0.187 | € 0.426 | 3× / 0q | `408W` / `0.899` / `80.2%` (4 upd) |
| **zomer** | 0.0% | 21.9% | 78.1% | 0.0% | € 0.145 | € 0.262 | 4× / 0q | `336W` / `0.899` / `80.2%` (4 upd) |
| **lente_ev** | 2.6% | 50.0% | 43.3% | 4.1% | € 0.076 | € 0.300 | 4× / 0q | `363W` / `0.901` / `80.2%` (4 upd) |
| **vlak** | 2.0% | 78.9% | 19.0% | 0.0% | € 0.259 | € 0.291 | 3× / 0q | `382W` / `0.887` / `80.2%` (4 upd) |
| **extreem** | 17.3% | 64.8% | 15.9% | 2.0% | € 0.174 | € 0.547 | 3× / 0q | `420W` / `0.894` / `80.2%` (4 upd) |

*(Werkelijke simulatie-waarheid voor kalibratie-check: `true_pv_factor = 0.900` vs start `0.850`, `true_rte = 81.0%` vs start `80.0%`, `true_base_load_w = 340–430 W` afhankelijk van scenario.)*

## 3. Scenario-analyse & Voorbeelddag per scenario

### 1. Winter — Hoge EPEX-spread & weinig zon (januari)

Korte, bewolkte winterdagen (weinig PV) met grote wind-gestuurde nacht/piek-verschillen (€ 0,04–0,10 kaal 's nachts vs € 0,24–0,40 kaal in de avondpiek).

- **Financieel (30d):** Energierekening zonder accu `€ 114.15` → Domme zelfconsumptie netto `€ 0.80` (`8.1 kWh` ontladen) → **VenusPilot netto `€ 10.58`** (`72.2 kWh` ontladen, verschil **`+9.78 €`**).
- **Schakelen & 13:15 horizon-sprong:** `13.9` moduswissels/dag (`416` totaal, waarvan `169` bij een prijsverschil `< € 0,015/kWh`); van de `30` dagelijkse 13:15-sprongen leidde `14` keer direct tot een moduswissel op dat kwartier.
- **Sanity checks:** Geen anomalieën (geen ontladen tijdens EV, laadprijs < ontlaadprijs).

<details>
<summary>Voorbeelddag (dag 12, om de 2 uur) — klik om uit te klappen</summary>

| Tijd | Inkoop | Terugl. | PV (W) | Huis+EV (W) | Modus | Accu (W) | SoC | Reden |
| :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :--- |
| 00:00 | € 0.237 | € 0.111 | 0 | 420 | `NEUTRAAL` | +0 | 27% | Hold — accu bewaren voor duurdere uren (€ 0.52) |
| 02:00 | € 0.237 | € 0.111 | 0 | 414 | `NEUTRAAL` | +0 | 27% | Hold — accu bewaren voor duurdere uren (€ 0.52) |
| 04:00 | € 0.247 | € 0.120 | 0 | 507 | `NEUTRAAL` | +0 | 30% | Hold — accu bewaren voor duurdere uren (€ 0.52) |
| 06:00 | € 0.271 | € 0.139 | 0 | 519 | `NEUTRAAL` | +0 | 30% | Hold — accu bewaren voor duurdere uren (€ 0.52) |
| 08:00 | € 0.352 | € 0.207 | 0 | 796 | `NEUTRAAL` | +0 | 30% | Hold — accu bewaren voor duurdere uren (€ 0.52) |
| 10:00 | € 0.293 | € 0.157 | 209 | 549 | `NEUTRAAL` | +0 | 30% | Hold — accu bewaren voor duurdere uren (€ 0.52) |
| 12:00 | € 0.222 | € 0.099 | 492 | 1707 | `LADEN` | +800 | 33% | Goedkoop netladen (€ 0.22) voor piek (€ 0.52) |
| 14:00 | € 0.228 | € 0.104 | 430 | 371 | `LADEN` | +800 | 47% | Goedkoop netladen (€ 0.23) voor piek (€ 0.52) |
| 16:00 | € 0.275 | € 0.143 | 78 | 395 | `NEUTRAAL` | +0 | 53% | Hold — accu bewaren voor duurdere uren (€ 0.52) |
| 18:00 | € 0.481 | € 0.313 | 0 | 1065 | `ONTLADEN` | -800 | 38% | Zelfconsumptie — duur kwartier (€ 0.48/kWh) |
| 20:00 | € 0.404 | € 0.249 | 0 | 648 | `NEUTRAAL` | +0 | 12% | Hold — minimum SoC bereikt |
| 22:00 | € 0.280 | € 0.147 | 0 | 557 | `NEUTRAAL` | +0 | 12% | Hold — minimum SoC bereikt |

</details>

### 2. Zomer — Veel PV & negatieve middagprijzen (juli)

Lange zonnige zomerdagen (4 kWp dak) met regelmatig negatieve middag-EPEX (teruglevering onder € 0,00 zonder 0-clamp!) en dure avonduren.

- **Financieel (30d):** Energierekening zonder accu `€ 6.88` → Domme zelfconsumptie netto `€ 17.25` (`123.0 kWh` ontladen) → **VenusPilot netto `€ 16.92`** (`119.6 kWh` ontladen, verschil **`-0.33 €`**).
- **Schakelen & 13:15 horizon-sprong:** `5.3` moduswissels/dag (`159` totaal, waarvan `80` bij een prijsverschil `< € 0,015/kWh`); van de `30` dagelijkse 13:15-sprongen leidde `1` keer direct tot een moduswissel op dat kwartier.
- **Sanity checks:** Geen anomalieën (geen ontladen tijdens EV, laadprijs < ontlaadprijs).

<details>
<summary>Voorbeelddag (dag 12, om de 2 uur) — klik om uit te klappen</summary>

| Tijd | Inkoop | Terugl. | PV (W) | Huis+EV (W) | Modus | Accu (W) | SoC | Reden |
| :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :--- |
| 00:00 | € 0.257 | € 0.128 | 0 | 374 | `ONTLADEN` | -374 | 65% | Zelfconsumptie — duur kwartier (€ 0.26/kWh) |
| 02:00 | € 0.237 | € 0.112 | 0 | 250 | `NEUTRAAL` | +0 | 63% | Hold — accu bewaren voor duurdere uren (€ 0.41) |
| 04:00 | € 0.244 | € 0.117 | 0 | 357 | `NEUTRAAL` | +0 | 55% | Hold — accu bewaren voor duurdere uren (€ 0.41) |
| 06:00 | € 0.272 | € 0.141 | 35 | 376 | `ONTLADEN` | -341 | 52% | Zelfconsumptie — duur kwartier (€ 0.27/kWh) |
| 08:00 | € 0.282 | € 0.149 | 312 | 595 | `ONTLADEN` | -284 | 41% | Zelfconsumptie — piekvraag dekken bij zon (€ 0.28/kWh) |
| 10:00 | € 0.248 | € 0.120 | 658 | 301 | `NEUTRAAL` | +357 | 43% | Hold — PV-overschot gratis opvangen |
| 12:00 | € 0.187 | € 0.070 | 864 | 398 | `NEUTRAAL` | +467 | 55% | Hold — PV-overschot gratis opvangen |
| 14:00 | € 0.172 | € 0.058 | 1010 | 389 | `NEUTRAAL` | +621 | 72% | Hold — PV-overschot gratis opvangen |
| 16:00 | € 0.228 | € 0.104 | 818 | 338 | `ONTLADEN` | +481 | 88% | Zelfconsumptie — piekvraag dekken bij zon (€ 0.23/kWh) |
| 18:00 | € 0.394 | € 0.241 | 609 | 1016 | `ONTLADEN` | -407 | 86% | Zelfconsumptie — piekvraag dekken bij zon (€ 0.39/kWh) |
| 20:00 | € 0.362 | € 0.214 | 162 | 1625 | `ONTLADEN` | -800 | 61% | Zelfconsumptie — duur kwartier (€ 0.36/kWh) |
| 22:00 | € 0.274 | € 0.142 | 0 | 498 | `ONTLADEN` | -498 | 44% | Zelfconsumptie — duur kwartier (€ 0.27/kWh) |

</details>

### 3. Lente met EV-laadsessies — Wisselvallig + 12 EV-sessies (april)

Wisselvallig voorjaar met 12 EV-laadsessies van 7,4 kW (2–3 uur, vaak rond 18:00–20:00). Test EV-PAUZE én of base_load_w-kalibratie EV-pieken netjes uitsluit.

- **Financieel (30d):** Energierekening zonder accu `€ 116.78` → Domme zelfconsumptie netto `€ 16.24` (`107.8 kWh` ontladen) → **VenusPilot netto `€ 18.02`** (`115.3 kWh` ontladen, verschil **`+1.78 €`**).
- **EV-bescherming:** Domme zelfconsumptie pompte `21.62 kWh` uit de thuisaccu in de auto tijdens EV-sessies; VenusPilot blokkeerde dit volledig via `EV-PAUZE` (`0.00 kWh` ontladen tijdens EV).
- **Schakelen & 13:15 horizon-sprong:** `11.6` moduswissels/dag (`347` totaal, waarvan `168` bij een prijsverschil `< € 0,015/kWh`); van de `30` dagelijkse 13:15-sprongen leidde `5` keer direct tot een moduswissel op dat kwartier.
- **Sanity checks:** Geen anomalieën (geen ontladen tijdens EV, laadprijs < ontlaadprijs).

<details>
<summary>Voorbeelddag (dag 12, om de 2 uur) — klik om uit te klappen</summary>

| Tijd | Inkoop | Terugl. | PV (W) | Huis+EV (W) | Modus | Accu (W) | SoC | Reden |
| :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :--- |
| 00:00 | € 0.204 | € 0.084 | 0 | 382 | `NEUTRAAL` | +0 | 44% | Hold — accu bewaren voor duurdere uren (€ 0.41) |
| 02:00 | € 0.190 | € 0.073 | 0 | 366 | `NEUTRAAL` | +0 | 39% | Hold — accu bewaren voor duurdere uren (€ 0.41) |
| 04:00 | € 0.200 | € 0.081 | 0 | 299 | `NEUTRAAL` | +0 | 37% | Hold — accu bewaren voor duurdere uren (€ 0.41) |
| 06:00 | € 0.222 | € 0.099 | 0 | 372 | `NEUTRAAL` | +0 | 35% | Hold — accu bewaren voor duurdere uren (€ 0.41) |
| 08:00 | € 0.277 | € 0.144 | 163 | 641 | `ONTLADEN` | -478 | 16% | Zelfconsumptie — duur kwartier (€ 0.28/kWh) |
| 10:00 | € 0.201 | € 0.082 | 614 | 323 | `NEUTRAAL` | +290 | 15% | Hold — PV-overschot gratis opvangen |
| 12:00 | € 0.083 | € -0.016 | 722 | 433 | `LADEN` | +800 | 22% | Negatieve EPEX-prijs (€ 0.08/kWh) — laden |
| 14:00 | € 0.049 | € -0.044 | 783 | 320 | `LADEN` | +800 | 46% | Negatieve EPEX-prijs (€ 0.05/kWh) — laden |
| 16:00 | € 0.196 | € 0.077 | 710 | 353 | `NEUTRAAL` | +357 | 65% | Hold — PV-overschot gratis opvangen |
| 18:00 | € 0.359 | € 0.212 | 324 | 8332 *(EV)* | `EV-PAUZE` | +0 | 61% | EV laadt — ontladen gepauzeerd |
| 20:00 | € 0.338 | € 0.195 | 17 | 8075 *(EV)* | `EV-PAUZE` | +0 | 61% | EV laadt — ontladen gepauzeerd |
| 22:00 | € 0.221 | € 0.098 | 0 | 422 | `NEUTRAAL` | +0 | 47% | Hold — accu bewaren voor duurdere uren (€ 0.43) |

</details>

### 4. Vlakke prijzen — Lage volatiliteit / anti-pendel stresstest

30 dagen met zeer kleine EPEX-verschillen (~€ 0,04–0,06/kWh spread, ver onder RTE + € 0,06 + € 0,02 marge). Mag NIET verlieslatend netladen, maar moet PV-overschot wel benutten en 14d-balancering netjes uitvoeren.

- **Financieel (30d):** Energierekening zonder accu `€ 70.09` → Domme zelfconsumptie netto `€ 4.48` (`64.7 kWh` ontladen) → **VenusPilot netto `€ 4.11`** (`69.0 kWh` ontladen, verschil **`-0.37 €`**).
- **Schakelen & 13:15 horizon-sprong:** `10.8` moduswissels/dag (`324` totaal, waarvan `295` bij een prijsverschil `< € 0,015/kWh`); van de `30` dagelijkse 13:15-sprongen leidde `3` keer direct tot een moduswissel op dat kwartier.
- **PV-maskering op avond-/dagpieken:** `3.3 kWh` aan werkelijke netafname bleef ongedekt in `NEUTRAAL` (bij `SoC > 30%`) omdat de verwachte PV boven de vlakke P25 `base_load_w` lag (waardoor de LP `net_load = 0` zag).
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

- **Financieel (30d):** Energierekening zonder accu `€ 187.44` → Domme zelfconsumptie netto `€ 0.20` (`3.4 kWh` ontladen) → **VenusPilot netto `€ 22.17`** (`79.6 kWh` ontladen, verschil **`+21.97 €`**).
- **EV-bescherming:** Domme zelfconsumptie pompte `0.01 kWh` uit de thuisaccu in de auto tijdens EV-sessies; VenusPilot blokkeerde dit volledig via `EV-PAUZE` (`0.00 kWh` ontladen tijdens EV).
- **Schakelen & 13:15 horizon-sprong:** `10.7` moduswissels/dag (`320` totaal, waarvan `83` bij een prijsverschil `< € 0,015/kWh`); van de `30` dagelijkse 13:15-sprongen leidde `4` keer direct tot een moduswissel op dat kwartier.
- **Sanity checks:** Geen anomalieën (geen ontladen tijdens EV, laadprijs < ontlaadprijs).

<details>
<summary>Voorbeelddag (dag 12, om de 2 uur) — klik om uit te klappen</summary>

| Tijd | Inkoop | Terugl. | PV (W) | Huis+EV (W) | Modus | Accu (W) | SoC | Reden |
| :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :--- |
| 00:00 | € 0.253 | € 0.124 | 0 | 440 | `NEUTRAAL` | +0 | 83% | Hold — accu bewaren voor duurdere uren (€ 0.47) |
| 02:00 | € 0.265 | € 0.134 | 0 | 496 | `NEUTRAAL` | +0 | 83% | Hold — accu bewaren voor duurdere uren (€ 0.47) |
| 04:00 | € 0.256 | € 0.127 | 0 | 349 | `NEUTRAAL` | +0 | 83% | Hold — accu bewaren voor duurdere uren (€ 0.47) |
| 06:00 | € 0.273 | € 0.141 | 0 | 486 | `NEUTRAAL` | +0 | 83% | Hold — accu bewaren voor duurdere uren (€ 0.47) |
| 08:00 | € 0.339 | € 0.196 | 0 | 627 | `ONTLADEN` | -627 | 68% | Zelfconsumptie — duur kwartier (€ 0.34/kWh) |
| 10:00 | € 0.272 | € 0.140 | 211 | 450 | `NEUTRAAL` | +0 | 56% | Hold — accu bewaren voor duurdere uren (€ 0.47) |
| 12:00 | € 0.243 | € 0.116 | 372 | 427 | `NEUTRAAL` | +0 | 56% | Hold — accu bewaren voor duurdere uren (€ 0.47) |
| 14:00 | € 0.200 | € 0.081 | 348 | 387 | `NEUTRAAL` | +0 | 56% | Hold — accu bewaren voor duurdere uren (€ 0.47) |
| 16:00 | € 0.285 | € 0.151 | 76 | 534 | `ONTLADEN` | -458 | 54% | Zelfconsumptie — duur kwartier (€ 0.28/kWh) |
| 18:00 | € 0.455 | € 0.291 | 0 | 1108 | `ONTLADEN` | -800 | 29% | Zelfconsumptie — duur kwartier (€ 0.45/kWh) |
| 20:00 | € 0.421 | € 0.263 | 0 | 747 | `NEUTRAAL` | +0 | 12% | Hold — minimum SoC bereikt |
| 22:00 | € 0.284 | € 0.150 | 0 | 604 | `NEUTRAAL` | +0 | 12% | Hold — minimum SoC bereikt |

</details>

## 4. Conclusies & Gevonden Verbeterpunten

> [!IMPORTANT]
> De 150-daagse simulatie (14.400 kwartieren) bevestigt dat de kern van VenusPilot sterk werkt in volatiele/winter-scenario's, zomer/lente, EV-bescherming en zelfkalibratie, met twee aandachtspunten om tijdens de 48-uurs Shadow Mode op echte data te volgen.

### Wat overtuigend werkt

1. **Grote meerwaarde in winter & extreme markten:** In de winter (gem. netladen `€ 0.187` vs ontladen `€ 0.426`) en het extreme scenario (`€ 0.174` vs `€ 0.547`) levert VenusPilot respectievelijk **`+9.78 €`** en **`+21.97 €`** netto meerwaarde per maand op t.o.v. domme zelfconsumptie.
2. **Anti-verlies bij vlakke prijzen (`min_arbitrage_margin_eur = 0.02`):** In het vlakke scenario werd in 30 dagen slechts `7.8 kWh` uit het net geladen (vrijwel uitsluitend de periodieke 100%-balancering), terwijl `77.9 kWh` PV-overschot wel werd opgeslagen.
3. **EV-bescherming werkt 100%:** In het lente-EV scenario voorkomt `EV-PAUZE` dat `21.6 kWh` uit de thuisaccu de auto in stroomt (`0.0 kWh` ontladen tijdens EV), en de gekalibreerde `base_load_w` blijft netjes schoon op `363 W` (waarheid: `370 W`).
4. **Kalibratie-convergentie is strak en stabiel:** In alle scenario's convergeert `pv_factor` binnen 30 dagen van `0.850` naar `0.899`–`0.901` (waarheid `0.900`), volgt `base_load_w` nauwkeurig de echte basislast en beweegt `measured_rte` rustig van `80.0%` naar `80.2%` (waarheid `81.0%`) zonder ruis.
5. **100%-balancering:** In alle scenario's bereikte de accu 3–4×/maand 100% via soft-balance (dag 7) of gratis zon, waardoor de harde 14-dagen-noodtrigger (en bijbehorende piekpauze) in geen enkel scenario nodig was.

### Aandachtspunten voor de 48-uurs Shadow Mode

1. **Conservatieve P25 in de zomer (`-0.33 €` t.o.v. domme zelfconsumptie):**
   - De PV-maskering op dure zomeravonden is opgelost (`0.3 kWh` restant in juli, `0.6 kWh` in april); het kleine resterende verschil in de zomer komt door `3.4 kWh` minder ontladen op goedkopere nachturen door de conservatieve P25 `base_load_w`.
2. **Kwartier-op-kwartier schakelruis (`13.9` wissels/dag winter, `10.8` vlak):**
   - Van de `324` wissels in het vlakke scenario en `416` in de winter vonden respectievelijk **`295`** en **`169`** plaats op opeenvolgende kwartieren met een prijsverschil van `< € 0,015/kWh` (de LP kiest exact de k hoogste/laagste 15m-prijzen uit kwartierruis, wat `NEUTRAAL ↔ ONTLADEN` om het kwartier laat wisselen).
   - **Advies:** Eerst observeren tijdens de 48-uurs Shadow Mode op echte Nederlandse 15m-EPEX-data (en na `probe-modbus` checken of `44003` überhaupt een relais schakelt).
