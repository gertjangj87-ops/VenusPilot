# VenusPilot — Architectuur & Aansturing

> **Taal / Language:** [English](../architecture_and_control.md) · **Nederlands** · [Overzicht (NL)](README.md) · [Installatie (NL)](installation_and_configuration.md)

Dit document legt op hoofdlijnen uit *hoe* VenusPilot keuzes maakt, *waarom* de architectuur zo is opgedeeld en hoe veiligheid en uitbreidbaarheid zijn geborgd — gericht op de oplossing, zonder te verdrinken in interne code-details.

---

## 1. Het grote geheel: twee snelheden + Core & Adapters

Een thuisbatterij goed aansturen vraagt om twee heel verschillende ritmes:
1. **Snelle nul-op-de-meter (~1 seconde):** Direct meebewegen met een waterkoker of een wolk voor de zonnepanelen.
2. **Strategische planning (elk kwartier, 36–72+ uur vooruit):** Bepalen *wanneer* netladen loont, *wanneer* lading bewaard moet worden voor een duurdere avondpiek, *wanneer* terugleveren aan het net loont en *wanneer* de batterij moet pauzeren voor de EV — op officiële Day-Ahead prijzen (`entsoe` / `energyzero_nl` met optionele automatische fallback) en optioneel verlengd met `b3nn0/EpexPredictor` (aanbevolen `72u` / `288` kwartieren; na `13:05 CET` direct overschreven door officiële prijzen).

VenusPilot **scheidt** die twee lagen bewust zodat updates of herstarts van de planner de 1-seconde-regeling nooit onderbreken, en kapselt elke externe koppeling in achter een kleine, verwisselbare **adapter**:

```mermaid
flowchart LR
    subgraph Fast["Snelle laag (~1s nul-op-de-meter)"]
        MeterHW["Slimme meter / CT-klem"] --> Sidecar["Fysieke CT of virtuele meter (AstraMeter / uni-meter)"]
        Sidecar -->|"~1s nul-op-de-meter"| BattHW["Thuisbatterij"]
    end

    subgraph VP["VenusPilot Core (Docker :8080)"]
        Core["LP-planner · Zelfkalibratie · Veiligheid · SQLite · HTTP-API"]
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
    A_Price <--|"15m day-ahead prijzen"| Market["Stroommarkt / leverancier"]
    A_Solar <--|"15m instraling"| Weather["Zonvoorspelling API"]
    Core <-->|"REST API (/api/*) + /live & /schedule"| Clients["Browser / Homey-app / Home Assistant"]
```

- **Merk-onafhankelijke kern (`src/venuspilot/core/`):** Bevat de LP-optimizer, zelfkalibratie, gedeelde batterijveiligheid (BMS-glitchfilter + LFP-celbalancering), SQLite-opslag, begrensde non-blocking logging en de lokale REST API + `/live` & `/schedule`-dashboards. De kern bevat **geen** merk- of domoticacode.
- **Verwisselbare adapters (`src/venuspilot/adapters/`):** Accu's, prijsbronnen, zonvoorspellers en slimme meters staan elk in een eigen map met contract, starter-template en geautomatiseerde contract-tests.
- **Optionele 1-seconde sidecars (`deploy/realtime_meter/`):** Te kiezen via Docker Compose-profielen (`astrameter`, `uni-meter`, of geen sidecar bij een fysieke CT-klem of accu met eigen P1-aansluiting).

---

## 2. Hoe de strategische optimizer denkt

Elk kwartier (en direct bij EV- of override-events) lost VenusPilot een deterministisch **Linear Program (LP)** op met SciPy HiGHS over alle beschikbare kwartieren (tot 36 uur officieel, of 72 uur tot 7 dagen met `epex_predictor`; rekentijd ~10–50 ms).

### 2.1 Aparte inkoop- en terugleverprijzen (inclusief negatieve prijzen)

Zonder saldering verschilt de inkoopprijs fors van de terugleververgoeding. VenusPilot rekent daarom met twee aparte tarieven (standaard de Nederlandse 2027-formule, volledig instelbaar onder `prices.tariff`):

```math
p_{\text{buy}}(t) = (1 + \text{BTW}) \cdot p_{\text{spot}}(t) + c_{\text{inkoop}} + c_{\text{EB}} \qquad p_{\text{sell}}(t) = p_{\text{spot}}(t) + c_{\text{bonus}}
```

Belangrijk: op $`p_{\text{sell}}(t)`$ zit **geen nul-begrenzing**. Zakt de spotprijs onder nul (bijv. op zonnige, winderige middagen), dan ziet de optimizer dat terugleveren geld kost en geeft hij voorrang aan het opslaan van eigen zonnestroom.

> **Geografische context:** Standaardinstellingen en simulaties richten zich op Nederland (zonder saldering, zonder vermogens-/capaciteitstarief). In landen met een capaciteitstarief (zoals België) of vaste terugleverregimes (zoals Duitsland) kunnen eigen prijs-/tariefadapters of aangepaste tariefparameters worden gebruikt.

### 2.2 Bruikbare AC-capaciteit (zonder dubbele aftrek)

In plaats van celcapaciteit dubbel te verkleinen met zowel DoD als rendement, modelleert de optimizer de accu direct in **bruikbare AC-ontlaadbare kWh** (bijv. `0 .. 4,70 kWh` over `12% .. 100%` SoC):

```math
e_{t+1} = e_t + \text{RTE} \cdot (c_{\text{grid}, t} + c_{\text{pv}, t}) - (d_{\text{house}, t} + d_{\text{export}, t})
```

Laden wordt geschaald met het werkelijke rendement (`RTE`); ontladen naar het huis ($`d_{\text{house}}`$) of terugleveren aan het net ($`d_{\text{export}}`$) gaat 1-op-1 van de bruikbare energie af.

### 2.3 Economische afweging en break-even

De LP minimaliseert de totale energierekening plus accuslijtage over de horizon en geeft overgebleven lading aan het eind van de horizon een conservatieve restwaarde ($`v_{\text{end}}`$):

```math
\min \sum_{t=0}^{N-1} \Big( (p_{\text{buy}, t} + m_{\text{arb}})\, c_{\text{grid}, t} + p_{\text{sell}, t}\, c_{\text{pv}, t} + (c_{\text{deg}} - p_{\text{buy}, t})\, d_{\text{house}, t} + (c_{\text{deg}} + m_{\text{arb}} - p_{\text{sell}, t})\, d_{\text{export}, t} \Big) - v_{\text{end}} \cdot e_N
```

Met de standaardwaarden ($`c_{\text{deg}} = €\ 0{,}02/\text{kWh}`$ ontladen, $`m_{\text{arb}} = €\ 0{,}01/\text{kWh}`$ op netladen en terugleverhandel, en `RTE = 80%`):
- **Gratis zonnestroom opslaan voor eigen verbruik** loont zodra de latere inkoopprijs boven $`p_{\text{sell}} / 0{,}80 + 0{,}02`$ ligt (bijv. teruglevering `€ 0,10` → later inkopen boven `€ 0,145`).
- **Netladen voor eigen verbruik** loont zodra de latere piek boven $`(p_{\text{buy}} + 0{,}01) / 0{,}80 + 0{,}02`$ ligt (bijv. laden op `€ 0,20` vraagt een latere piek boven `€ 0,283` — een veiligheidsbuffer van `€ 0,0325/kWh` boven puur RTE-verlies).
- **Actief terugleveren (`EXPORT`)** schakelt pas in nadat waardevoller eigen verbruik is gedekt en de terugleverprijs hoger is dan laad-/alternatieve kosten + RTE + `€ 0,03/kWh` (vooral sterk bij het verschuiven van negatieve middagzon naar positieve avondpieken of bij extreme prijspieken).

Vóór publicatie van de prijzen van morgen (rond `13:05 CET`) verzint VenusPilot geen nep-prijzen door vandaag te kopiëren: hij plant over de rest van vandaag met een stabiele restwaarde gebaseerd op de hele dag.

### 2.4 De 5 standen

De continue LP-uitkomst wordt omgezet naar vijf standen, aangevuld met twee praktijkregels:
- **Slim stand-by bij zon en piekvraag:** Op dure, zonnige uren waar gemiddelde zon en gemiddeld verbruik elkaar ongeveer in evenwicht houden, kiest VenusPilot toch `DISCHARGE` (zelfconsumptie) in plaats van `HOLD` — zo vangt de accu zonoverschot op én springt hij direct bij als je gaat koken of het verbruik richting `P75` schiet.
- **Rustig schakelen (anti-klapper):** Kleine prijsschommelingen rond het kantelpunt (`mode_hysteresis_eur`) en losse 15-minuten netlaad-piekjes (`min_charge_block_quarters`) worden uitgefilterd om relais en flash-geheugen te sparen.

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

## 3. Zelflerende kalibratie (zonder weekschema's)

VenusPilot leert drie fysieke waarden continu uit je eigen SQLite-historie (`telemetry_15m`, 90 dagen bewaard), zonder dat je vakanties of weekschema's hoeft in te vullen:

| Parameter | Wat hij leert | Hoe hij veilig meebeweegt |
| :--- | :--- | :--- |
| **Huisverbruik (`load_profile_w`)** | Gemiddeld verbruik (excl. EV) in 5 instelbare dagdelen (`night`, `morning`, `afternoon`, `evening_peak`, `late_evening`) | Berekent daggemiddelden over de laatste 7 afgeronde dagen met exponentiële recentheidsweging (halveringstijd 5 dagen) en leidt `P25`/`P50`/`P75` af: **Tukey's trimean** (`0,25·P25 + 0,50·P50 + 0,25·P75`) stuurt de LP, terwijl `P75` piekuren beschermt. Eén afwijkende dag weegt hoogstens 21% (kan het profiel niet kapen), terwijl meerdere dagen airco binnen 2–3 dagen worden opgepakt. |
| **Zon-opbrengstfactor (`pv_factor`)** | Verhouding tussen echte paneelopbrengst en ruwe weervoorspelling | Wordt dagelijks op zonnige dagen met voldoende data rustig bijgesteld (`α = 0,10`, begrensd op `[0,50; 1,30]`). Vangt schaduw, hellingshoek en omvormerrendement automatisch op. |
| **Rendement (`measured_rte`)** | Werkelijke AC-naar-AC efficiëntie van de accu (incl. omzettings- en sluipverlies) | Gemeten uit de cumulatieve kWh-tellers gecorrigeerd voor SoC-verschil, pas na genoeg tijd én doorvoer (`≥ 7 dagen` en `≥ 15 kWh`), traag afgevlakt (`α = 0,05`, begrensd op `[0,74; 0,86]`). |

---

## 4. Hardwareveiligheid & 24/7 betrouwbaarheid

Omdat VenusPilot onbemand 24/7 een fysieke batterij aanstuurt, zit veiligheid in de kern én wordt elke community-adapter getoetst via geautomatiseerde contract-tests:

- **Shadow Mode (`DRY_RUN=true` standaard):** Draait volledige polling, planning, logging en dashboard zonder één enkele schrijfopdracht naar de batterij te sturen.
- **Hardware stop-doel (`target_soc`):** Bij netladen schrijft VenusPilot (op compatibele accu's) het geplande eindpercentage direct naar de accu, zodat laden zelfstandig stopt als de server uitvalt.
- **Write-on-change, read-back & drift circuit breaker:** Drivers schrijven alleen bij een echte wijziging, lezen de nieuwe stand terug ter controle en pauzeren bij herhaalde fouten automatisch (met alert) om flash/EEPROM-slijtage te voorkomen.
- **BMS-glitchfilter:** Korte `0%`-uitlezingen of onmogelijke vermogens-/spanningspieken worden genegeerd tot meerdere opeenvolgende metingen ze bevestigen.
- **Piekbewuste LFP-celbalancering (7–14 dagen):** Streeft vanaf dag 7 naar een natuurlijke 100%-lading (op zon of daluren) en dwingt vanaf dag 14 100% af, maar **pauzeert in `HOLD` tijdens prijspieken** zodat balanceren nooit dure piekstroom koopt.
- **EV-laadbescherming:** `POST /api/ev` blokkeert ontladen direct (`< 1 s`), gebruikt een debounce (`45 s`) tegen klapperen, blokkeert conflicterende overrides (`HTTP 409` op `DISCHARGE`/`EXPORT` tijdens actief EV-laden zonder `force=true`) en heeft een persistente 12-uurs veiligheidstimeout.
- **Offline-bestendig & begrensde opslag:** Prijs- en zonvoorspellingen worden gecachet in SQLite WAL zodat herstarts tijdens een API-storing gewoon doorplannen. Elke nacht om `03:20` wordt automatisch een backup gemaakt (7 dagen bewaard), logs zijn begrensd in RAM en schijf met automatische secret-masking, en `/health` + watchdog herstellen vastgelopen taken schoon.

### Gedrag bij storingen

| Situatie | Direct gedrag | Herstel & melding |
| :--- | :--- | :--- |
| **Host crasht tijdens `CHARGE`** | Accu stopt zelfstandig op zijn hardware `target_soc`-limiet. | Docker herstart de container; stand, balansvoortgang en caches worden uit SQLite hersteld. |
| **Accu onbereikbaar of schrijffout** | Verbinding sluit netjes; circuit breaker voorkomt eindeloze schrijfpogingen. | Stuurt één gededupliceerde melding; probeert automatisch later of bij nieuwe stand opnieuw. |
| **Slimme meter valt weg (`stale`)** | Losse P1-Bridge schakelt veilig af (`HTTP 503` of `0 W`) zodat virtuele meters geen bevroren waardes gebruiken. | Melding na 60 s; herverbindt automatisch met backoff. |
| **Prijs- of weer-API offline** | Plant door op gecachte SQLite-data; raakt de cache (> 36 u) leeg, dan veilige fallback naar `DISCHARGE`. | Probeert elk uur opnieuw; één melding bij fallback. |
| **Externe domotica-hub herstart** | Kernregelaar en 1-seconde-lus draaien volledig zelfstandig door op je Docker-host. | Externe apps lezen bij herstel `GET /api/status` & `alarms`; 12u EV-timeout voorkomt vastzittende `EV_PAUSE`. |

---

## 5. VenusPilot uitbreiden

Wil je een andere accu, buitenlandse prijsbron, weerbron, slimme meter of domoticaplatform toevoegen?
- Bekijk de contracten, starter-templates (`_template.py`) en handleidingen per map in **[src/venuspilot/adapters/README.md](../../src/venuspilot/adapters/README.md)**.
- Lees **[CONTRIBUTING.md](../../CONTRIBUTING.md)** voor de PR-checklist en contract-testsuites (`tests/contracts/`).
- Bekijk **[docs/compatibility.md](../compatibility.md)** voor ondersteunde adapters en maintainers.
