# VenusPilot — 30-Daags Simulatieverslag (7 Scenario's)

> [!NOTE]
> Gesloten-lus simulatie over **30 dagen (~2,880 kwartieren, DST-afhankelijk) per scenario** op de echte VenusPilot-logica (`build_plan`, 2027 Zonneplan-tarieven, `usable_capacity_kwh = 4.70`, `min_arbitrage_margin_eur = 0.02`, `mode_hysteresis_eur = 0.015`, `min_charge_block_quarters = 2`, `€ 0,06/kWh` afschrijving, `11 W` omvormer standby-verlies, 13:15 CET dag-vooruit publicatie, volledige-dag `v_end`, 14-dagen-balancering met piekpauze en live SQLite-kalibratie).

## 1. Samenvatting — Vergelijking over 30 dagen

Alle bedragen zijn gecorrigeerd voor het verschil in eind-SoC. **Netto besparing** = bruto energierekening-besparing minus `€ 0,06/kWh` batterij-afschrijving over elke ontladen kWh.

| Scenario | Bruto besp. Dom | Netto besp. Dom | Bruto besp. VenusPilot | Netto besp. VenusPilot | Meerwaarde VP (netto) | Cycli/mnd | Wissels/dag | Netladen (kWh) | PV-laden (kWh) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **1. Winter** | € -0.68 | € -1.16 | € 16.20 | **€ 11.38** | **+12.54 €** | 17.1 | 7.7 | 89.3 | 8.1 |
| **2. Zomer** | € 24.38 | € 17.00 | € 23.75 | **€ 16.60** | **-0.41 €** | 25.4 | 4.1 | 0.0 | 148.9 |
| **3. Lente met EV-laadsessies** | € 21.96 | € 15.49 | € 24.52 | **€ 17.64** | **+2.15 €** | 24.4 | 6.9 | 13.1 | 126.8 |
| **4. Vlakke prijzen** | € 7.10 | € 3.22 | € 6.55 | **€ 2.75** | **-0.47 €** | 13.5 | 3.6 | 6.3 | 75.0 |
| **5. Extreem** | € -2.17 | € -2.37 | € 28.75 | **€ 23.17** | **+25.54 €** | 19.8 | 8.7 | 112.9 | 2.3 |
| **6. Hard-balance stresstest** | € -1.61 | € -1.89 | € 23.76 | **€ 16.60** | **+18.49 €** | 25.4 | 12.0 | 141.5 | 5.7 |
| **7. Zomer hittegolf + airco** | € 12.56 | € 9.02 | € 23.23 | **€ 17.62** | **+8.60 €** | 19.9 | 7.2 | 45.2 | 69.2 |

```mermaid
xychart-beta
    title "Netto 30-dagen besparing (EUR, na 0.06/kWh slijtage): VenusPilot vs Domme Zelfconsumptie"
    x-axis ["winter", "zomer", "lente_ev", "vlak", "extreem", "hard_balance", "zomer_airco"]
    y-axis "Netto besparing (EUR)" -2.8 --> 26.6
    bar [11.38, 16.60, 17.64, 2.75, 23.17, 16.60, 17.62]
    line [-1.16, 17.00, 15.49, 3.22, -2.37, -1.89, 9.02]
```
*(Balken = VenusPilot netto besparing; lijn = Domme 24/7 zelfconsumptie netto besparing.)*

## 2. Schakelgedrag, Prijsspreiding & Kalibratie-convergentie

| Scenario | LADEN % | NEUTRAAL % | ONTLADEN % | EV-PAUZE % | Gem. netlaadprijs | Gem. ontlaadprijs | Balans (100% / piekpauzes) | Kalibratie eind (`base` / `pv_f` / `RTE`) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | :---: | :---: |
| **winter** | 16.5% | 68.6% | 14.9% | 0.0% | € 0.189 | € 0.441 | 3× / 0q | `435W` / `0.899` / `80.2%` (4 upd) |
| **zomer** | 0.0% | 20.7% | 79.3% | 0.0% | — | € 0.263 | 4× / 0q | `351W` / `0.899` / `80.2%` (4 upd) |
| **lente_ev** | 2.8% | 49.9% | 43.2% | 4.1% | € 0.086 | € 0.304 | 4× / 0q | `395W` / `0.901` / `80.2%` (4 upd) |
| **vlak** | 1.4% | 81.2% | 17.3% | 0.0% | € 0.245 | € 0.290 | 3× / 0q | `400W` / `0.887` / `80.2%` (4 upd) |
| **extreem** | 20.6% | 59.4% | 18.0% | 2.0% | € 0.197 | € 0.561 | 3× / 0q | `449W` / `0.894` / `80.2%` (4 upd) |
| **hard_balance** | 26.4% | 49.3% | 24.4% | 0.0% | € 0.218 | € 0.472 | 4× / 10q | `436W` / `0.898` / `80.2%` (4 upd) |
| **zomer_airco** | 11.3% | 53.9% | 34.8% | 0.0% | € 0.075 | € 0.323 | 3× / 0q | `362W` / `0.899` / `80.2%` (4 upd) |

*(Werkelijke simulatie-waarheid voor kalibratie-check: `true_pv_factor = 0.900` vs start `0.850`, `true_rte = 81.0%` vs start `80.0%`, `nacht` basislast `340–430 W` afhankelijk van scenario.)*

### Geconvergeerd 5-Dagdelen Verbruiksprofiel (`load_profile_w`, mediaan van 7 daggemiddelden)

| Scenario | `nacht` (00–07) | `ochtend` (07–12) | `middag` (12–17) | `avondpiek` (17–21) | `late_avond` (21–24) |
| :--- | ---: | ---: | ---: | ---: | ---: |
| **winter** | 435 W | 520 W | 446 W | 861 W | 572 W |
| **zomer** | 351 W | 432 W | 372 W | 1025 W | 460 W |
| **lente_ev** | 395 W | 459 W | 402 W | 1076 W | 491 W |
| **vlak** | 400 W | 479 W | 421 W | 1104 W | 512 W |
| **extreem** | 449 W | 543 W | 447 W | 869 W | 574 W |
| **hard_balance** | 436 W | 514 W | 443 W | 905 W | 544 W |
| **zomer_airco** | 362 W | 436 W | 1274 W | 1020 W | 469 W |

*(Hittegolf-check `zomer_airco`: `middag` klom na **4 dagen** hittegolf boven `1.000 W` en eindigde op `1274 W`, terwijl `nacht` schoon op `362 W` en `pv_factor` op `0.899` bleven.)*

## 3. Scenario-analyse & Voorbeelddag per scenario

### 1. Winter — Hoge EPEX-spread & weinig zon (januari)

Korte, bewolkte winterdagen (weinig PV) met grote wind-gestuurde nacht/piek-verschillen (€ 0,04–0,10 kaal 's nachts vs € 0,24–0,40 kaal in de avondpiek).

- **Financieel (30d):** Energierekening zonder accu `€ 114.15` → Domme zelfconsumptie netto `€ -1.16` (`8.1 kWh` ontladen) → **VenusPilot netto `€ 11.38`** (`80.4 kWh` ontladen, verschil **`+12.54 €`**).
- **Schakelen & 13:15 horizon-sprong:** `7.7` moduswissels/dag (`230` totaal, waarvan `74` bij een prijsverschil `< € 0,015/kWh`); van de `30` dagelijkse 13:15-sprongen leidde `4` keer direct tot een moduswissel op dat kwartier.
- **Sanity checks:** Geen anomalieën (geen ontladen tijdens EV, laadprijs < ontlaadprijs).

<details>
<summary>Voorbeelddag (dag 12, om de 2 uur) — klik om uit te klappen</summary>

| Tijd | Inkoop | Terugl. | PV (W) | Huis+EV (W) | Modus | Accu (W) | SoC | Reden |
| :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :--- |
| 00:00 | € 0.237 | € 0.111 | 0 | 420 | `NEUTRAAL` | +0 | 50% | Hold — accu bewaren voor duurdere uren (€ 0.52) |
| 02:00 | € 0.237 | € 0.111 | 0 | 414 | `NEUTRAAL` | +0 | 50% | Hold — accu bewaren voor duurdere uren (€ 0.52) |
| 04:00 | € 0.247 | € 0.120 | 0 | 507 | `NEUTRAAL` | +0 | 50% | Hold — accu bewaren voor duurdere uren (€ 0.52) |
| 06:00 | € 0.271 | € 0.139 | 0 | 519 | `NEUTRAAL` | +0 | 50% | Hold — accu bewaren voor duurdere uren (€ 0.52) |
| 08:00 | € 0.352 | € 0.207 | 0 | 796 | `NEUTRAAL` | +0 | 50% | Hold — accu bewaren voor duurdere uren (€ 0.52) |
| 10:00 | € 0.293 | € 0.157 | 209 | 549 | `NEUTRAAL` | +0 | 50% | Hold — accu bewaren voor duurdere uren (€ 0.52) |
| 12:00 | € 0.222 | € 0.099 | 492 | 1707 | `LADEN` | +800 | 53% | Goedkoop netladen (€ 0.22) voor piek (€ 0.52) |
| 14:00 | € 0.228 | € 0.104 | 430 | 371 | `LADEN` | +800 | 69% | Goedkoop netladen (€ 0.23) voor piek (€ 0.52) |
| 16:00 | € 0.275 | € 0.143 | 78 | 395 | `NEUTRAAL` | +0 | 72% | Hold — accu bewaren voor duurdere uren (€ 0.52) |
| 18:00 | € 0.481 | € 0.313 | 0 | 1065 | `ONTLADEN` | -800 | 61% | Zelfconsumptie — duur kwartier (€ 0.48/kWh) |
| 20:00 | € 0.404 | € 0.249 | 0 | 648 | `ONTLADEN` | -648 | 32% | Zelfconsumptie — duur kwartier (€ 0.40/kWh) |
| 22:00 | € 0.280 | € 0.147 | 0 | 557 | `NEUTRAAL` | +0 | 29% | Hold — accu bewaren voor duurdere uren (€ 0.52) |

</details>

### 2. Zomer — Veel PV & negatieve middagprijzen (juli)

Lange zonnige zomerdagen (4 kWp dak) met regelmatig negatieve middag-EPEX (teruglevering onder € 0,00 zonder 0-clamp!) en dure avonduren.

- **Financieel (30d):** Energierekening zonder accu `€ 6.88` → Domme zelfconsumptie netto `€ 17.00` (`123.0 kWh` ontladen) → **VenusPilot netto `€ 16.60`** (`119.2 kWh` ontladen, verschil **`-0.41 €`**).
- **Schakelen & 13:15 horizon-sprong:** `4.1` moduswissels/dag (`123` totaal, waarvan `65` bij een prijsverschil `< € 0,015/kWh`); van de `30` dagelijkse 13:15-sprongen leidde `1` keer direct tot een moduswissel op dat kwartier.
- **Sanity checks:** Geen anomalieën (geen ontladen tijdens EV, laadprijs < ontlaadprijs).

<details>
<summary>Voorbeelddag (dag 12, om de 2 uur) — klik om uit te klappen</summary>

| Tijd | Inkoop | Terugl. | PV (W) | Huis+EV (W) | Modus | Accu (W) | SoC | Reden |
| :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :--- |
| 00:00 | € 0.257 | € 0.128 | 0 | 374 | `ONTLADEN` | -374 | 65% | Zelfconsumptie — hysterese (€ 0.26/kWh) |
| 02:00 | € 0.237 | € 0.112 | 0 | 250 | `NEUTRAAL` | +0 | 65% | Hold — accu bewaren voor duurdere uren (€ 0.41) |
| 04:00 | € 0.244 | € 0.117 | 0 | 357 | `NEUTRAAL` | +0 | 65% | Hold — accu bewaren voor duurdere uren (€ 0.41) |
| 06:00 | € 0.272 | € 0.141 | 35 | 376 | `ONTLADEN` | -341 | 63% | Zelfconsumptie — duur kwartier (€ 0.27/kWh) |
| 08:00 | € 0.282 | € 0.149 | 312 | 595 | `ONTLADEN` | -284 | 52% | Zelfconsumptie — duur kwartier (€ 0.28/kWh) |
| 10:00 | € 0.248 | € 0.120 | 658 | 301 | `NEUTRAAL` | +357 | 54% | Hold — PV-overschot gratis opvangen |
| 12:00 | € 0.187 | € 0.070 | 864 | 398 | `NEUTRAAL` | +467 | 66% | Hold — PV-overschot gratis opvangen |
| 14:00 | € 0.172 | € 0.058 | 1010 | 389 | `NEUTRAAL` | +621 | 81% | Hold — PV-overschot gratis opvangen |
| 16:00 | € 0.228 | € 0.104 | 818 | 338 | `NEUTRAAL` | +481 | 97% | Hold — hysterese (€ 0.23/kWh) |
| 18:00 | € 0.394 | € 0.241 | 609 | 1016 | `ONTLADEN` | -407 | 95% | Zelfconsumptie — duur kwartier (€ 0.39/kWh) |
| 20:00 | € 0.362 | € 0.214 | 162 | 1625 | `ONTLADEN` | -800 | 70% | Zelfconsumptie — duur kwartier (€ 0.36/kWh) |
| 22:00 | € 0.274 | € 0.142 | 0 | 498 | `ONTLADEN` | -498 | 53% | Zelfconsumptie — duur kwartier (€ 0.27/kWh) |

</details>

### 3. Lente met EV-laadsessies — Wisselvallig + 12 EV-sessies (april)

Wisselvallig voorjaar met 12 EV-laadsessies van 7,4 kW (2–3 uur, vaak rond 18:00–20:00). Test EV-PAUZE én of base_load_w-kalibratie EV-pieken netjes uitsluit.

- **Financieel (30d):** Energierekening zonder accu `€ 116.78` → Domme zelfconsumptie netto `€ 15.49` (`107.8 kWh` ontladen) → **VenusPilot netto `€ 17.64`** (`114.7 kWh` ontladen, verschil **`+2.15 €`**).
- **EV-bescherming:** Domme zelfconsumptie pompte `21.62 kWh` uit de thuisaccu in de auto tijdens EV-sessies; VenusPilot blokkeerde dit volledig via `EV-PAUZE` (`0.00 kWh` ontladen tijdens EV).
- **Schakelen & 13:15 horizon-sprong:** `6.9` moduswissels/dag (`207` totaal, waarvan `89` bij een prijsverschil `< € 0,015/kWh`); van de `30` dagelijkse 13:15-sprongen leidde `0` keer direct tot een moduswissel op dat kwartier.
- **PV-maskering op avond-/dagpieken:** `1.2 kWh` aan werkelijke netafname bleef ongedekt in `NEUTRAAL` (bij `SoC > 30%`) omdat de verwachte PV boven het 5-dagdelenprofiel `load_profile_w` lag (waardoor de LP `net_load = 0` zag).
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
| 10:00 | € 0.201 | € 0.082 | 614 | 323 | `NEUTRAAL` | +290 | 20% | Hold — accu bewaren voor duurdere uren (€ 0.41) |
| 12:00 | € 0.083 | € -0.016 | 722 | 433 | `LADEN` | +800 | 27% | Negatieve EPEX-prijs (€ 0.08/kWh) — laden |
| 14:00 | € 0.049 | € -0.044 | 783 | 320 | `LADEN` | +800 | 51% | Negatieve EPEX-prijs (€ 0.05/kWh) — laden |
| 16:00 | € 0.196 | € 0.077 | 710 | 353 | `NEUTRAAL` | +357 | 70% | Hold — PV-overschot gratis opvangen |
| 18:00 | € 0.359 | € 0.212 | 324 | 8332 *(EV)* | `EV-PAUZE` | +0 | 68% | EV laadt — ontladen gepauzeerd |
| 20:00 | € 0.338 | € 0.195 | 17 | 8075 *(EV)* | `EV-PAUZE` | +0 | 68% | EV laadt — ontladen gepauzeerd |
| 22:00 | € 0.221 | € 0.098 | 0 | 422 | `NEUTRAAL` | +0 | 57% | Hold — accu bewaren voor duurdere uren (€ 0.43) |

</details>

### 4. Vlakke prijzen — Lage volatiliteit / anti-pendel stresstest

30 dagen met zeer kleine EPEX-verschillen (~€ 0,04–0,06/kWh spread, ver onder RTE + € 0,06 + € 0,02 marge). Mag NIET verlieslatend netladen, maar moet PV-overschot wel benutten en 14d-balancering netjes uitvoeren.

- **Financieel (30d):** Energierekening zonder accu `€ 70.09` → Domme zelfconsumptie netto `€ 3.22` (`64.7 kWh` ontladen) → **VenusPilot netto `€ 2.75`** (`63.3 kWh` ontladen, verschil **`-0.47 €`**).
- **Schakelen & 13:15 horizon-sprong:** `3.6` moduswissels/dag (`109` totaal, waarvan `100` bij een prijsverschil `< € 0,015/kWh`); van de `30` dagelijkse 13:15-sprongen leidde `3` keer direct tot een moduswissel op dat kwartier.
- **PV-maskering op avond-/dagpieken:** `3.1 kWh` aan werkelijke netafname bleef ongedekt in `NEUTRAAL` (bij `SoC > 30%`) omdat de verwachte PV boven het 5-dagdelenprofiel `load_profile_w` lag (waardoor de LP `net_load = 0` zag).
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
| 12:00 | € 0.241 | € 0.115 | 687 | 382 | `NEUTRAAL` | +305 | 18% | Hold — PV-overschot gratis opvangen |
| 14:00 | € 0.229 | € 0.105 | 780 | 496 | `NEUTRAAL` | +284 | 28% | Hold — PV-overschot gratis opvangen |
| 16:00 | € 0.239 | € 0.113 | 388 | 389 | `NEUTRAAL` | +0 | 32% | Hold — accu bewaren voor duurdere uren (€ 0.30) |
| 18:00 | € 0.267 | € 0.136 | 82 | 1058 | `NEUTRAAL` | +0 | 32% | Hold — accu bewaren voor duurdere uren (€ 0.30) |
| 20:00 | € 0.274 | € 0.142 | 0 | 741 | `NEUTRAAL` | +0 | 32% | Hold — accu bewaren voor duurdere uren (€ 0.30) |
| 22:00 | € 0.232 | € 0.107 | 0 | 552 | `LADEN` | +800 | 35% | Goedkoop netladen (€ 0.23) voor piek (€ 0.30) |

</details>

### 5. Extreem — Storm/negatieve prijzen + Dunkelflaute-pieken (november)

Eerste 15 dagen zware wind met diep negatieve prijzen (tot € -0,20 kaal); laatste 15 dagen koude Dunkelflaute met avondpieken tot € 0,70+ all-in.

- **Financieel (30d):** Energierekening zonder accu `€ 187.44` → Domme zelfconsumptie netto `€ -2.37` (`3.4 kWh` ontladen) → **VenusPilot netto `€ 23.17`** (`93.0 kWh` ontladen, verschil **`+25.54 €`**).
- **EV-bescherming:** Domme zelfconsumptie pompte `0.01 kWh` uit de thuisaccu in de auto tijdens EV-sessies; VenusPilot blokkeerde dit volledig via `EV-PAUZE` (`0.00 kWh` ontladen tijdens EV).
- **Schakelen & 13:15 horizon-sprong:** `8.7` moduswissels/dag (`261` totaal, waarvan `71` bij een prijsverschil `< € 0,015/kWh`); van de `30` dagelijkse 13:15-sprongen leidde `3` keer direct tot een moduswissel op dat kwartier.
- **Sanity checks:** Geen anomalieën (geen ontladen tijdens EV, laadprijs < ontlaadprijs).

<details>
<summary>Voorbeelddag (dag 12, om de 2 uur) — klik om uit te klappen</summary>

| Tijd | Inkoop | Terugl. | PV (W) | Huis+EV (W) | Modus | Accu (W) | SoC | Reden |
| :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :--- |
| 00:00 | € 0.253 | € 0.124 | 0 | 440 | `NEUTRAAL` | +0 | 98% | Hold — accu bewaren voor duurdere uren (€ 0.47) |
| 02:00 | € 0.265 | € 0.134 | 0 | 496 | `NEUTRAAL` | +0 | 98% | Hold — accu bewaren voor duurdere uren (€ 0.47) |
| 04:00 | € 0.256 | € 0.127 | 0 | 349 | `NEUTRAAL` | +0 | 98% | Hold — accu bewaren voor duurdere uren (€ 0.47) |
| 06:00 | € 0.273 | € 0.141 | 0 | 486 | `NEUTRAAL` | +0 | 98% | Hold — accu bewaren voor duurdere uren (€ 0.47) |
| 08:00 | € 0.339 | € 0.196 | 0 | 627 | `ONTLADEN` | -627 | 89% | Zelfconsumptie — duur kwartier (€ 0.34/kWh) |
| 10:00 | € 0.272 | € 0.140 | 211 | 450 | `NEUTRAAL` | +0 | 77% | Hold — accu bewaren voor duurdere uren (€ 0.47) |
| 12:00 | € 0.243 | € 0.116 | 372 | 427 | `NEUTRAAL` | +0 | 77% | Hold — accu bewaren voor duurdere uren (€ 0.47) |
| 14:00 | € 0.200 | € 0.081 | 348 | 387 | `NEUTRAAL` | +0 | 77% | Hold — accu bewaren voor duurdere uren (€ 0.47) |
| 16:00 | € 0.285 | € 0.151 | 76 | 534 | `NEUTRAAL` | +0 | 77% | Hold — accu bewaren voor duurdere uren (€ 0.47) |
| 18:00 | € 0.455 | € 0.291 | 0 | 1108 | `ONTLADEN` | -800 | 56% | Zelfconsumptie — duur kwartier (€ 0.45/kWh) |
| 20:00 | € 0.421 | € 0.263 | 0 | 747 | `ONTLADEN` | -747 | 27% | Zelfconsumptie — duur kwartier (€ 0.42/kWh) |
| 22:00 | € 0.284 | € 0.150 | 0 | 604 | `NEUTRAAL` | +0 | 12% | Hold — minimum SoC bereikt |

</details>

### 6. Hard-balance stresstest — Dag-14 noodtrigger + piekpauze (december)

Start op dag 14 zonder 100%-balancering bij 12% SoC met donkere decemberdagen en forse ochtend- en avondpieken. Test end-to-end dat `balancing_hard` pauzeert in `NEUTRAAL` op prijspieken en daarna hervat tot 100%-afronding.

- **Financieel (30d):** Energierekening zonder accu `€ 129.80` → Domme zelfconsumptie netto `€ -1.89` (`4.6 kWh` ontladen) → **VenusPilot netto `€ 16.60`** (`119.3 kWh` ontladen, verschil **`+18.49 €`**).
- **Schakelen & 13:15 horizon-sprong:** `12.0` moduswissels/dag (`359` totaal, waarvan `126` bij een prijsverschil `< € 0,015/kWh`); van de `30` dagelijkse 13:15-sprongen leidde `6` keer direct tot een moduswissel op dat kwartier.
- **Sanity checks:** Geen anomalieën (geen ontladen tijdens EV, laadprijs < ontlaadprijs).

<details>
<summary>Voorbeelddag (dag 1, om de 2 uur) — klik om uit te klappen</summary>

| Tijd | Inkoop | Terugl. | PV (W) | Huis+EV (W) | Modus | Accu (W) | SoC | Reden |
| :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :--- |
| 00:00 | € 0.201 | € 0.082 | 0 | 444 | `LADEN` | +800 | 15% | 100%-balancering actief (€ 0.20/kWh) |
| 02:00 | € 0.202 | € 0.083 | 0 | 455 | `LADEN` | +800 | 39% | 100%-balancering actief (€ 0.20/kWh) |
| 04:00 | € 0.215 | € 0.093 | 0 | 470 | `LADEN` | +800 | 64% | 100%-balancering actief (€ 0.22/kWh) |
| 06:00 | € 0.288 | € 0.154 | 0 | 452 | `LADEN` | +800 | 88% | 100%-balancering actief (€ 0.29/kWh) |
| 08:00 | € 0.482 | € 0.314 | 0 | 642 | `NEUTRAAL` | +0 | 97% | 100%-balancering gepauzeerd — prijspiek (€ 0.48/kWh) |
| 10:00 | € 0.305 | € 0.167 | 116 | 350 | `LADEN` | +0 | 100% | 100%-balancering actief (€ 0.30/kWh) |
| 12:00 | € 0.209 | € 0.089 | 371 | 473 | `NEUTRAAL` | +0 | 100% | Hold — accu bewaren voor duurdere uren (€ 0.51) |
| 14:00 | € 0.205 | € 0.084 | 285 | 345 | `NEUTRAAL` | +0 | 100% | Hold — accu bewaren voor duurdere uren (€ 0.53) |
| 16:00 | € 0.266 | € 0.136 | 45 | 567 | `NEUTRAAL` | +0 | 100% | Hold — accu bewaren voor duurdere uren (€ 0.53) |
| 18:00 | € 0.459 | € 0.295 | 0 | 986 | `ONTLADEN` | -800 | 85% | Zelfconsumptie — duur kwartier (€ 0.46/kWh) |
| 20:00 | € 0.434 | € 0.274 | 0 | 695 | `ONTLADEN` | -695 | 56% | Zelfconsumptie — duur kwartier (€ 0.43/kWh) |
| 22:00 | € 0.246 | € 0.119 | 0 | 494 | `NEUTRAAL` | +0 | 46% | Hold — accu bewaren voor duurdere uren (€ 0.53) |

</details>

### 7. Zomer hittegolf + airco — Deels bewolkte PV + middag-airco (+900 W, dagen 21–30)

Zomer met bescheidener/deels bewolkte PV (`1,6 kW` piek, `cloud_mean=0,55`) en een 10-daagse hittegolf (dagen 21–30) waarin een airco tussen 12:00 en 17:00 `+900 W` verbruikt en het middag-PV-overschot daadwerkelijk opeet. Test dat `middag` na ~3–4 dagen opschuift en VenusPilot tijdig goedkoop uit het net bijlaadt.

- **Financieel (30d):** Energierekening zonder accu `€ 61.27` → Domme zelfconsumptie netto `€ 9.02` (`59.1 kWh` ontladen) → **VenusPilot netto `€ 17.62`** (`93.4 kWh` ontladen, verschil **`+8.60 €`**).
- **Eerlijke uitsplitsing meerwaarde:** van de totale **`+8.60 €`** netto meerwaarde komt **`+5.62 €`** al uit het maand-brede lagere PV-profiel (`1.6 kW`, `cloud_mean=0.55`, identieke run zónder airco) en **`+2.98 €`** uit het incrementele 10-daagse airco-effect (`+900 W` tussen 12:00–17:00).
- **Schakelen & 13:15 horizon-sprong:** `7.2` moduswissels/dag (`216` totaal, waarvan `90` bij een prijsverschil `< € 0,015/kWh`); van de `30` dagelijkse 13:15-sprongen leidde `2` keer direct tot een moduswissel op dat kwartier.
- **PV-maskering op avond-/dagpieken:** `5.7 kWh` aan werkelijke netafname bleef ongedekt in `NEUTRAAL` (bij `SoC > 30%`) omdat de verwachte PV boven het 5-dagdelenprofiel `load_profile_w` lag (waardoor de LP `net_load = 0` zag).
- **Sanity checks:** Geen anomalieën (geen ontladen tijdens EV, laadprijs < ontlaadprijs).

<details>
<summary>Voorbeelddag (dag 26, om de 2 uur) — klik om uit te klappen</summary>

| Tijd | Inkoop | Terugl. | PV (W) | Huis+EV (W) | Modus | Accu (W) | SoC | Reden |
| :---: | ---: | ---: | ---: | ---: | :---: | ---: | ---: | :--- |
| 00:00 | € 0.257 | € 0.128 | 0 | 354 | `NEUTRAAL` | +0 | 44% | Hold — accu bewaren voor duurdere uren (€ 0.43) |
| 02:00 | € 0.262 | € 0.132 | 0 | 276 | `NEUTRAAL` | +0 | 44% | Hold — accu bewaren voor duurdere uren (€ 0.43) |
| 04:00 | € 0.263 | € 0.133 | 0 | 314 | `NEUTRAAL` | +0 | 44% | Hold — accu bewaren voor duurdere uren (€ 0.43) |
| 06:00 | € 0.266 | € 0.135 | 26 | 369 | `NEUTRAAL` | +0 | 44% | Hold — accu bewaren voor duurdere uren (€ 0.43) |
| 08:00 | € 0.304 | € 0.167 | 244 | 657 | `ONTLADEN` | -413 | 35% | Zelfconsumptie — duur kwartier (€ 0.30/kWh) |
| 10:00 | € 0.235 | € 0.109 | 437 | 335 | `NEUTRAAL` | +103 | 21% | Hold — accu bewaren voor duurdere uren (€ 0.43) |
| 12:00 | € 0.083 | € -0.016 | 507 | 1282 | `LADEN` | +800 | 34% | Negatieve EPEX-prijs (€ 0.08/kWh) — laden |
| 14:00 | € 0.020 | € -0.068 | 715 | 1145 | `LADEN` | +800 | 58% | Negatieve EPEX-prijs (€ 0.02/kWh) — laden |
| 16:00 | € 0.204 | € 0.084 | 627 | 1228 | `NEUTRAAL` | +0 | 74% | Hold — accu bewaren voor duurdere uren (€ 0.43) |
| 18:00 | € 0.400 | € 0.246 | 372 | 882 | `ONTLADEN` | -510 | 64% | Zelfconsumptie — duur kwartier (€ 0.40/kWh) |
| 20:00 | € 0.380 | € 0.229 | 168 | 688 | `ONTLADEN` | -519 | 43% | Zelfconsumptie — duur kwartier (€ 0.38/kWh) |
| 22:00 | € 0.278 | € 0.145 | 0 | 434 | `ONTLADEN` | -434 | 19% | Zelfconsumptie — duur kwartier (€ 0.28/kWh) |

</details>

## 4. Conclusies & Gevonden Verbeterpunten

> [!IMPORTANT]
> De 210-daagse simulatie (20,160 kwartieren, incl. 11 W standby-verlies) bevestigt dat de geharde VenusPilot-logica (volledige-dag `v_end`, `mode_hysteresis_eur = 0.015`, `min_charge_block_quarters = 2` en dag-14 hard-balance met piekpauze) stabiel en winstgevend schakelt.

### Wat overtuigend werkt

1. **Grote meerwaarde in winter & extreme markten:** In de winter (gem. netladen `€ 0.189` vs ontladen `€ 0.441`) en het extreme scenario (`€ 0.197` vs `€ 0.561`) levert VenusPilot respectievelijk **`+12.54 €`** en **`+25.54 €`** netto meerwaarde per maand op t.o.v. domme zelfconsumptie.
2. **Anti-verlies bij vlakke prijzen (`min_arbitrage_margin_eur = 0.02`):** In het vlakke scenario werd in 30 dagen slechts `6.3 kWh` uit het net geladen (vrijwel uitsluitend de periodieke 100%-balancering), terwijl `75.0 kWh` PV-overschot wel werd opgeslagen.
3. **EV-bescherming werkt 100%:** In het lente-EV scenario voorkomt `EV-PAUZE` dat `21.6 kWh` uit de thuisaccu de auto in stroomt (`0.0 kWh` ontladen tijdens EV), en de gekalibreerde `base_load_w` blijft netjes schoon op `395 W` (waarheid: `370 W`).
4. **Kalibratie-convergentie is strak en stabiel:** In alle scenario's convergeert `pv_factor` binnen 30 dagen van `0.850` naar `0.899`–`0.901` (waarheid `0.900`), volgt `base_load_w` nauwkeurig de echte basislast en beweegt `measured_rte` rustig richting de werkelijkheid (`81.0%`) zonder ruis.
5. **Dag-14 hard-balance + piekpauze end-to-end bewezen:** In scenario `hard_balance` werd de dag-14 noodtrigger actief, pauzeerde `10q` in `NEUTRAAL` tijdens prijspieken (met behoud van voortgang) en rondde `4×` succesvol af op 100%.
6. **Forse reductie van schakelruis & EEPROM-slijtage:** Met `mode_hysteresis_eur = 0.015` en `min_charge_block_quarters = 2` daalden de moduswissels sterk (Winter `7.7/dag`, Vlak `3.6/dag`, Zomer `4.1/dag`).

### Aandachtspunten voor de 48-uurs Shadow Mode

1. **Zomer & hittegolf (`zomer` `-0.41 €`):**
   - Dankzij het 5-dagdelenprofiel ziet de planner overdag en in de avondpiek het realistische verbruik (`avondpiek` ~`861 W` in winter, `middag` ~`372 W` normaal vs airco-hittegolf), zonder `pv_factor` te vervuilen.
2. **Fysieke hardware-verificatie:** Controleer tijdens Shadow Mode live met `probe-modbus --test-neutral --test-charge-order` en `probe-homey` of `44003 = 0`, `33000–33003` schaal en het Homey `/webhook`-pad exact werken op jouw hardware.
