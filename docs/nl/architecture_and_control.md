# VenusPilot — Architectuur & Aansturing

> **Taal / Language:** [English](../architecture_and_control.md) · **Nederlands** · [Overzicht (NL)](README.md) · [Installatie (NL)](installation_and_configuration.md)

Dit document legt op hoofdlijnen uit *hoe* VenusPilot keuzes maakt, *waarom* de architectuur zo is opgedeeld en hoe veiligheid en zelfkalibratie werken — gericht op de oplossing, zonder te verdrinken in interne code-details.

---

## 1. Het grote geheel: twee snelheden + Core & Adapters

Een thuisbatterij goed aansturen vraagt om twee heel verschillende ritmes:
1. **Snelle nul-op-de-meter (~1 seconde):** Direct meebewegen met een waterkoker of een wolk voor de zonnepanelen.
2. **Strategische planning (elk kwartier, 36–72+ uur vooruit):** Bepalen *wanneer* netladen loont, *wanneer* lading bewaard moet worden voor een duurdere avondpiek, *wanneer* terugleveren aan het net loont en *wanneer* de batterij moet pauzeren voor de EV — op officiële Day-Ahead prijzen (`entsoe` of `energyzero_nl`, met optionele automatische fallback) en optioneel verlengd met `b3nn0/EpexPredictor` (aanbevolen `72u` / `288` kwartieren; na `13:05 CET` direct overschreven door officiële prijzen).

VenusPilot **scheidt** die twee lagen bewust zodat updates of herstarts van de planner de 1-seconde-regeling nooit onderbreken, en kapselt elke externe koppeling in achter een kleine, verwisselbare **adapter**:

```mermaid
flowchart LR
    subgraph Fast["Snelle laag (~1s nul-op-de-meter)"]
        MeterHW["Slimme meter / CT-klem"] --> Sidecar["Fysieke CT of virtuele meter (AstraMeter / uni-meter)"]
        Sidecar -->|"~1s nul-op-de-meter"| BattHW["Thuisbatterij"]
    end

    subgraph VP["VenusPilot Core (Docker :8080)"]
        Core["LP-planner · Calibration 2.0 · Veiligheid · SQLite · HTTP-API"]
        A_Batt["Batterij-adapter"]
        A_Price["Prijs- & tarief-adapter"]
        A_Solar["Zon-adapter"]
        A_Meter["Meter-adapter"]

        Core <--> A_Batt
        Core <-- A_Price
        Core <-- A_Solar
        Core <-- A_Meter
    end

    A_Batt <-->|"15m standen + 30s telemetrie"| BattHW
    A_Meter <--|"30s netto vermogen + kWh"| MeterHW
    A_Price <--|"15m day-ahead + optionele ML-staart"| Market["ENTSO-E / EnergyZero / EpexPredictor"]
    A_Solar <--|"15m GTI + DNI/DHI"| Weather["Zonvoorspelling API"]
    Core <-->|"REST API (/api/*) + /live & /schedule"| Clients["Browser / Homey-app / Home Assistant"]
```

- **Merk-onafhankelijke kern (`src/venuspilot/core/`):** Bevat de LP-optimizer, Load Profile 2.0 & Calibration 2.0, gedeelde batterijveiligheid (BMS-glitchfilter + LFP-celbalancering), SQLite WAL-opslag, begrensde non-blocking logging en de lokale REST API + `/live` & `/schedule`-dashboards. De kern bevat **geen** merk- of domoticacode.
- **Verwisselbare adapters (`src/venuspilot/adapters/`):** Accu's, prijsbronnen, zonvoorspellers en slimme meters staan elk in een eigen map met contract, starter-template en geautomatiseerde contract-tests.
- **Optionele sidecars (`deploy/realtime_meter/` & `docker-compose.yml`):** Te kiezen via Docker Compose-profielen (`astrameter`, `uni-meter`, `predictor`, of zonder sidecar bij een fysieke CT-klem of alleen officiële prijzen).

---

## 2. Hoe de strategische optimizer denkt

Elk kwartier (en direct bij EV-, aanwezigheids- of override-events) lost VenusPilot een deterministisch **Linear Program (LP)** op met SciPy HiGHS over alle beschikbare kwartieren (tot 36u officieel, of 72u–7d met `EpexPredictor`; rekentijd ~10–50 ms).

### 2.1 Aparte inkoop- en terugleverprijzen (inclusief negatieve prijzen)

Zonder saldering verschilt de inkoopprijs fors van de terugleververgoeding. VenusPilot rekent daarom met twee aparte tarieven (standaard de Nederlandse 2027-formule, volledig instelbaar onder `prices.tariff`):

```math
p_{\text{buy}}(t) = (1 + \text{BTW}) \cdot p_{\text{spot}}(t) + c_{\text{inkoop}} + c_{\text{EB}}
```

Voor teruglevering rekent $`p_{\text{sell}}(t)`$ met $`p_{\text{spot}}(t) + c_{\text{bonus}}`$ en optioneel een multiplier voor positieve uren (`sell_bonus_multiplier`, strikt begrensd op $`p_{\text{spot}}(t) > 0`$ zodat negatieve prijzen nooit worden versterkt). Op $`p_{\text{sell}}(t)`$ zit **geen nul-begrenzing**: zakt de spotprijs onder nul, dan ziet de optimizer dat terugleveren geld kost, geeft hij voorrang aan zon opslaan en zet hij `curtail_pv_recommended` aan zodra de accu vol of verzadigd is tijdens negatieve teruglevering.

> **Geografische context:** Standaardinstellingen en simulaties richten zich op Nederland (zonder saldering, zonder capaciteitstarief). In landen met een capaciteitstarief (zoals België) of vaste terugleverregimes (zoals Duitsland) kunnen `prices.tariff` of regionale adapters worden aangepast.

### 2.2 Bruikbare AC-capaciteit & 2-traps rendement

In plaats van celcapaciteit dubbel te verkleinen met zowel DoD als rendement, modelleert de optimizer de accu direct in **bruikbare AC-ontlaadbare kWh** (aanbevolen Marstek Venus E 3.0 standaard: `4,10 kWh` over `15% .. 100%` SoC, automatisch bijgesteld via `measured_usable_kwh`):

```math
e_{t+1} = e_t + \text{RTE} \cdot (c_{\text{grid}, t} + c_{\text{pv}, t}) - (d_{\text{house}, t} + d_{\text{export}, t})
```

Om het werkelijke omvormerrendement te benaderen zonder het pure LP-model (geen MILP) los te laten, ondersteunen zowel laden als ontladen een optionele **2-traps efficiëntie** (`charge_low_tier_w`, `discharge_low_tier_w` en `*_high_tier_rte_penalty`):
- De LP vult eerst de zuinige **lage trap** (bijv. tot `1.500 W`).
- Alleen als een kort prijsdal, zonpiek of steile avondpiek het rechtvaardigt, schakelt hij door naar de **hoge trap** (bijv. `1.500–2.500 W`, met een kleine extra RTE-straf).
- Op `800 W`-opstellingen (of met penalty `0.0`) valt dit automatisch terug op 1 trap.
- Onzuinig laaglast-ontladen (`< 60 W`) wordt buiten de LP opgevangen in de 1-seconde meterlaag (`MIN_DISCHARGE_POWER` + `MIN_POWER_HYSTERESIS` in AstraMeter).

### 2.3 Economische afweging, break-even & schaduwprijzen

De LP minimaliseert de totale energierekening plus accuslijtage over de horizon en geeft overgebleven lading aan het eind een conservatieve restwaarde ($`v_{\text{end}}`$):

```math
\min \sum_{t=0}^{N-1} \Big( (p_{\text{buy}, t} + m_{\text{arb}})\, c_{\text{grid}, t} + p_{\text{sell}, t}\, c_{\text{pv}, t} + (c_{\text{deg}} - p_{\text{buy}, t})\, d_{\text{house}, t} + (c_{\text{deg}} + m_{\text{arb}} - p_{\text{sell}, t})\, d_{\text{export}, t} \Big) - v_{\text{end}} \cdot e_N
```

Met de standaardwaarden ($`c_{\text{deg}} = €\ 0{,}02/\text{kWh}`$ ontladen, $`m_{\text{arb}} = €\ 0{,}01/\text{kWh}`$ op netladen en terugleverhandel, en `RTE = 80%`):
- **Gratis zonnestroom opslaan voor eigen verbruik** loont zodra de latere inkoopprijs boven $`p_{\text{sell}} / 0{,}80 + 0{,}02`$ ligt (bijv. teruglevering `€ 0,10` → later inkopen boven `€ 0,145`).
- **Netladen voor eigen verbruik** loont zodra de latere piek boven $`(p_{\text{buy}} + 0{,}01) / 0{,}80 + 0{,}02`$ ligt (bijv. laden op `€ 0,20` vraagt een latere piek boven `€ 0,283`).
- **Actief terugleveren (`EXPORT`)** schakelt pas in nadat waardevoller eigen verbruik is gedekt en de terugleverprijs hoger is dan laad-/alternatieve kosten + RTE + slijtage + marge.
- **Transparante "Waarom niet?"-schaduwprijzen:** Voor elk `HOLD`-kwartier berekent VenusPilot uit de LP-duaalwaarde (`marginal_energy_value_eur_kwh`) de exacte laad- en ontlaaddrempel in de `/schedule`-tooltip (bijv. `Hold — value € 0.24/kWh (charge < € 0.19, dis > € 0.26)`).

Zonder `EpexPredictor` verzint VenusPilot nooit nep-prijzen voor morgen door vandaag te kopiëren. Met `EpexPredictor` verlengen voorspelde kwartieren (`is_predicted: true`) de horizon soepel (aanbevolen `72u`) en worden ze rond `13:05 CET` direct overschreven door officiële prijzen.

### 2.4 De 5 standen

De continue LP-uitkomst wordt omgezet naar vijf standen, aangevuld met twee praktijkregels:
- **Slim stand-by bij zon en piekvraag:** Op dure, zonnige uren waar zon en verbruik elkaar ongeveer in evenwicht houden, kiest VenusPilot toch `DISCHARGE` (zelfconsumptie) in plaats van `HOLD` — zo vangt de accu zonoverschot op én springt hij direct bij voor koken of `P75`-pieken.
- **Rustig schakelen (anti-klapper & zaagtand-bewust):** Kleine prijsschommelingen op `t = 0` (`mode_hysteresis_eur`) en losse 15-minuten laadpiekjes (`min_charge_block_quarters`, met behoud van echte ±4-kwartiers uurdips) worden uitgefilterd om relais en flash-geheugen te sparen.

```mermaid
stateDiagram-v2
    [*] --> HOLD
    HOLD --> CHARGE : Goedkope/negatieve netstroom of 100%-balans
    HOLD --> DISCHARGE : Dure uren (of zonnige piek stand-by)
    HOLD --> EXPORT : Lucratieve terugleverpiek (indien ondersteund)
    DISCHARGE --> HOLD : Goedkopere uren, min SoC of balans-piekpauze
    DISCHARGE --> EXPORT : Terugleverpiek boven huisvraag
    EXPORT --> DISCHARGE : Terugleverpiek voorbij, huispiek blijft
    EXPORT --> HOLD : Piek voorbij of min SoC bereikt
    CHARGE --> HOLD : Blok afgerond of balans-piekpauze
    CHARGE --> DISCHARGE : Direct door naar dure piekuren

    DISCHARGE --> EV_PAUSE : EV-laden start (<1 s)
    EXPORT --> EV_PAUSE : EV-laden start (<1 s)
    HOLD --> EV_PAUSE : EV-laden start (<1 s)
    CHARGE --> EV_PAUSE : EV start (als meeladen geblokkeerd is)
    EV_PAUSE --> DISCHARGE : EV stopt (na debounce) -> piekuren
    EV_PAUSE --> HOLD : EV stopt (na debounce) -> daluren
    EV_PAUSE --> CHARGE : Goedkoop laadblok (als meeladen mag)
```

---

## 3. Zelflerende kalibratie (Load Profile 2.0 & Calibration 2.0)

VenusPilot leert huisverbruik, zonne-opbrengst en echte accuconditie continu uit je eigen SQLite-historie (`telemetry_15m`, 90 dagen bewaard), zonder weekschema's:

| Parameter | Wat hij leert | Hoe hij veilig meebeweegt |
| :--- | :--- | :--- |
| **Afdekbaar verbruik (`load_profile_coverable_w` + 24u-profiel)** | Huisverbruik (excl. EV en `away`) **afgetopt op `max_discharge_w`** (zodat 3 kW oven-/drogerpieken de LP niet te veel laten bijladen) | Gebruikt recentheidsgewogen `P25`/`P50`/`P75`-kwantielen (**Tukey's trimean**) over 5 dagdelen; na ≥ 7 dagen schone historie schakelt hij vloeiend door naar een **24-uurs weekdag/weekend-uurprofiel** met gladde terugval op de 5 blokken. |
| **Afwezigheidsvloer (`away_base_load_w`)** | Zuiver sluipverbruik bij afwezigheid (`POST /api/state` → `away`) | Afgeleid uit het rustigste nachtvenster (`04:00–07:00` P25) in plaats van het hele nachtgemiddelde; `away`-kwartieren vervuilen het normale profiel niet. |
| **Zon-opbrengst (`pv_factor` + Multi-Plane NNLS)** | Echte dakopbrengst t.o.v. weervoorspelling (schaduw, helling, omvormer) | Stelt `pv_factor` dagelijks rustig bij (`α = 0,10`, `[0,50; 1,30]`). Met `pv_multiplane_enabled: true` draait een 4-vlaks NNLS-model (Oost/Zuid/West/Plat) op Open-Meteo DNI/DHI eerst in schaduw en mengt het pas in zodra de MAE aantoonbaar lager is dan `pv_factor`. |
| **Bruikbare capaciteit (`measured_usable_kwh`)** | Werkelijke AC-ontlaadbare kWh binnen je `min_soc_pct..max_soc_pct`-venster | Geleerd uit echte laad-/ontlaadcycli met voldoende SoC-slag, rustig afgevlakt en begrensd tegen BMS-ruis. |
| **Sluipverbruik & cyclus-RTE (`measured_standby_loss_w`, `measured_rte`)** | Stilstandsverlies los van zuiver omzettingsrendement | Meet sluipverbruik apart tijdens `HOLD`-periodes en trekt dat af vóór het bepalen van `measured_rte` (`α = 0,05`, `[0,74; 0,86]`). |
| **BMS-drift (`last_bms_drift_pct`)** | Verschil tussen verwachte en gemelde SoC bij 100%-balancering | Wordt bij elke 100% LFP-balancering vastgelegd zodat sluipende coulomb-counter-drift direct zichtbaar is. |

---

## 4. Hardwareveiligheid & 24/7 betrouwbaarheid

Omdat VenusPilot onbemand 24/7 een fysieke batterij aanstuurt, zit veiligheid in de kern én wordt elke community-adapter getoetst via geautomatiseerde contract-tests:

- **Shadow Mode (`DRY_RUN=true` standaard):** Draait volledige polling, planning, logging en dashboards zonder één schrijfopdracht naar de batterij te sturen.
- **Hardware stop-doel (`target_soc`):** Bij netladen schrijft VenusPilot (op compatibele accu's) het geplande eindpercentage direct naar de accu, zodat laden zelfstandig stopt als de server uitvalt.
- **Write-on-change, read-back & drift circuit breaker:** Drivers schrijven alleen bij een echte wijziging, lezen de nieuwe stand terug ter controle en pauzeren bij herhaalde fouten automatisch (met alarm) om flash/EEPROM-slijtage te voorkomen.
- **BMS-glitchfilter:** Korte `0%`-uitlezingen of onmogelijke vermogens-/spanningspieken worden genegeerd tot meerdere opeenvolgende metingen ze bevestigen.
- **Piekbewuste LFP-celbalancering (7–14 dagen):** Streeft vanaf dag 7 naar een natuurlijke 100%-lading (gericht op het einde van het verwachte zonoverschot vóór de avondpiek) en dwingt vanaf dag 14 100% af, maar **pauzeert in `HOLD` tijdens prijspieken**.
- **EV-laadbescherming & persistente status:** `POST /api/ev` blokkeert ontladen direct (`< 1 s`) met instelbare lookahead (`ev_lookahead_quarters: 8` = 2u), `45 s` release-debounce, fail-closed override-interlocks (`HTTP 409` op `DISCHARGE`/`EXPORT` tijdens actief EV-laden zonder `force=true`) en een 12-uurs veiligheidstimeout. EV-status, aanwezigheid (`home`/`away` met TTL) en handmatige overrides blijven allemaal bewaard in SQLite na een herstart.
- **Offline-bestendig & begrensde opslag:** Prijs- en zonvoorspellingen worden gecachet in SQLite WAL (en een non-blocking boot-retry haalt `EpexPredictor` automatisch op na een VM-herstart). Elke nacht om `03:20` wordt automatisch een backup gemaakt (7 dagen bewaard), logs zijn begrensd met automatische secret-masking, en `/health` + watchdog herstellen vastgelopen taken schoon.

### Gedrag bij storingen

| Situatie | Direct gedrag | Herstel & melding |
| :--- | :--- | :--- |
| **Host crasht tijdens `CHARGE`** | Accu stopt zelfstandig op zijn hardware `target_soc`-limiet. | Docker herstart de container; stand, overrides, EV/away-status, balansvoortgang en caches worden uit SQLite hersteld. |
| **Accu onbereikbaar of schrijffout** | Verbinding sluit netjes; circuit breaker voorkomt eindeloze schrijfpogingen. | Zet `alarms.battery_unreachable` / `circuit_breaker_open`; probeert automatisch later of bij nieuwe stand opnieuw. |
| **Slimme meter valt weg (`stale`)** | Losse P1-Bridge schakelt veilig af (`HTTP 503` of `0 W`) zodat virtuele meters geen bevroren waardes gebruiken. | Zet `alarms.meter_stale` na 60 s; herverbindt automatisch met backoff. |
| **Prijs- of weer-API offline** | Valt eerst terug op `fallback_type`, daarna op gecachte SQLite-data; raakt de cache leeg, dan veilige fallback naar `DISCHARGE`. | Probeert automatisch opnieuw; zet `alarms.epex_fallback` bij fallback. |
| **Externe domotica-hub herstart** | Kernregelaar en 1-seconde-lus draaien volledig zelfstandig door op je Docker-host. | Externe apps lezen bij herstel `GET /api/status` & `alarms`; 12u EV-timeout en `away` TTL voorkomen vastzittende statussen. |

---

## 5. VenusPilot uitbreiden

Wil je een andere accu, buitenlandse prijsbron, weerbron of slimme meter toevoegen?
- Bekijk de contracten, starter-templates (`_template.py`) en handleidingen per map in **[src/venuspilot/adapters/README.md](../../src/venuspilot/adapters/README.md)**.
- Lees **[CONTRIBUTING.md](../../CONTRIBUTING.md)** voor de PR-checklist en contract-testsuites (`tests/contracts/`).
- Bekijk **[docs/compatibility.md](../compatibility.md)** voor ondersteunde adapters en maintainers.
