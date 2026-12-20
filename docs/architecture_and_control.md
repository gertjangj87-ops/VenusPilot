# VenusPilot: technische documentatie

VenusPilot is een lokale regelaar voor de Marstek Venus E 3.0 thuisbatterij. Het uitgangspunt is simpel: de batterij vullen met eigen zonnestroom of goedkope netstroom, en die energie pas gebruiken wanneer stroom het duurst is. Voor een paar cent verschil blijft de accu stil staan, zodat hij niet onnodig slijt.

## In het kort

De aansturing werkt op twee snelheden. Elke seconde wordt het netto verbruik van de slimme meter uitgelezen, zodat de batterij binnen ongeveer een seconde kan bijregelen als je een apparaat aanzet of als er een wolk voor de zon trekt. Elk kwartier kijkt de planner tot 36 uur vooruit met echte kwartierprijzen (inclusief die van morgen zodra ze rond 13:05 bekend zijn) en een lokale zonvoorspelling.

Achter de planning zit geen zwarte doos of AI, maar een vaste wiskundige berekening. Die rekent met de echte kosten: het omzettingsverlies van de batterij, een vast bedrag voor slijtage (`€ 0,06/kWh`), een kleine extra marge en aparte prijzen voor inkopen en terugleveren (ook bij negatieve prijzen). De batterij laadt alleen uit het net als het prijsverschil die kosten goedmaakt, en kiest per kwartier een van vier standen: `LADEN`, `ONTLADEN`, `NEUTRAAL` (vasthouden, maar onverwachte zon wel opvangen) of `EV-PAUZE` (niet ontladen terwijl de auto laadt). Kleine prijsschommelingen worden genegeerd om onrustig schakelen te voorkomen.

Op basis van de afgelopen week leert VenusPilot hoeveel stroom je gemiddeld gebruikt in vijf dagdelen (nacht, ochtend, middag, avondpiek en late avond). Een losse wasdag of avondje uit eten verandert daar weinig aan, maar draait tijdens een hittegolf elke middag de airco, dan schuift de planning binnen een paar dagen mee. Op eenzelfde manier houdt hij bij hoeveel je panelen echt opwekken vergeleken met het weerbericht, en hoe efficiënt de batterij in de praktijk is.

Alles draait op je eigen netwerk. Bij het laden uit het net geeft VenusPilot altijd een maximaal stoppercentage rechtstreeks door aan de batterij, zodat hij ook bij een servercrash zelf stopt. Na elke schakeling wordt gecontroleerd of de batterij echt heeft geluisterd, en elke een à twee weken laadt hij een keer vol tot 100% om de cellen in balans te houden.

Hieronder staat op technisch niveau hoe de volledige keten in elkaar zit: van de 1-seconde DSMR-stroom via `p1-bridge` en AstraMeter, tot het 15-minuten Linear Program (LP), de Modbus TCP (`:502`) registervolgordes, de veiligheidsmechanismen en de SQLite-kalibratie.

---

## 1. Architectuur in drie lagen

De stabiliteit van het systeem komt door de scheiding tussen de snelle nul-op-de-meter-regeling (~1 s) en de prijs- en accuplanning (15 min):

```mermaid
flowchart TD
    Dongle["Homey Energy Dongle (DSMR 5.0 WebSocket)"] -->|"1 Hz raw DSMR chunks"| Bridge["p1-bridge (Docker, 0.0.0.0:8081)"]
    Bridge -->|"GET 127.0.0.1:8081/api/p1 (stale: 503 of 0W)"| Astra["AstraMeter (Docker, network_mode: host)"]
    Astra -->|"UDP virtuele Marstek CT002 (~0,6-1,0 s)"| Marstek["Marstek Venus E 3.0 (LAN UTP, V144+)"]

    Bridge -->|"GET http://p1-bridge:8081/api/p1 (30s poll + kWh-tellerdelta)"| VP["VenusPilot (Docker :8080 + SQLite WAL)"]
    EZ["EnergyZero Public v1 (96 kwartierprijzen/dag)"] -->|"EPEX 15m (uurs + >13:05 CET)"| VP
    OM["Open-Meteo (minutely_15 GTI, -15m uitgelijnd)"] -->|"PV-forecast 15m (uurs)"| VP
    VP <-->|"Modbus TCP :502 (Unit ID 1, enkele socket + Lock)"| Marstek

    Homey["Homey Pro / Self-Hosted (Local API Bearer)"] -->|"POST /api/ev & /api/override (X-API-Key header)"| VP
    Homey -->|"GET Insights 7d (03:10, URL-encoded) + optioneel live PV / EV-poll"| VP
    VP -->|"PUT 7 AVD-capabilities (60s + bij moduswissel)"| Homey
    VP -->|"GET /webhook?event=...&tag=... (30m cooldown)"| Homey
    Homey -.->|"Dashboard iframe /schedule (lokaal LAN / Tailscale)"| VP
```

### Waarom de protocollen elkaar niet in de weg zitten

| Laag | Component | Frequentie | Protocol | Taak |
| :--- | :--- | :--- | :--- | :--- |
| Operationeel (snel) | `p1-bridge` + `astrameter` | `1 Hz` / `~0,6–1,0 s` | WebSocket → HTTP JSON → UDP | Vertaalt het gesaldeerde P1-netvermogen naar een virtuele CT002-meter. De Marstek regelt in zijn eigen *Zelfconsumptie*-stand zelf op 0 W. |
| Planning en bewaking | `venuspilot` | `30 s` poll / `15 min` plan | Modbus TCP (`:502`) | Bepaalt per kwartier of de Marstek mag ontladen, moet vasthouden of moet netladen, en bewaakt de accu met read-back en watchdogs. Het kwartiergemiddelde `grid_avg_w` komt primair uit de cumulatieve DSMR kWh-tellerdelta (met 30s-samples als fallback). |
| Presentatie en events | `Homey` | `60 s` + event-driven | Homey Local REST API | Toont 7 kerngetallen en Insights, stuurt pushmeldingen en geeft direct door wanneer de EV-laadpaal start of stopt. |

- **Procesisolatie:** `p1-bridge` draait in een eigen container op dezelfde `venuspilot:local` image (`command: python -m venuspilot.p1_bridge`). Een herstart of update van `venuspilot` raakt de 1-seconde-lus van AstraMeter dus niet.
- **Netwerk, Docker en log-rotatie:** `astrameter` draait op `network_mode: host` (nodig voor Marstek UDP-broadcast discovery) met `command: ["astrameter", "-c", "/config/config.ini"]` en `DASHBOARD_ALLOW_WRITE = False` in `config.ini`. `p1-bridge` bindt op `0.0.0.0:8081`, publiceert op de host alleen `127.0.0.1:8081:8081` voor `astrameter`, en is voor `venuspilot` intern bereikbaar via `http://p1-bridge:8081/api/p1`. Alle drie de services gebruiken Docker log-rotatie (`max-size: 10m`, `max-file: 5`). `p1-bridge` en `venuspilot` hebben een Docker `healthcheck` op `/health` (plus een interne watchdog op `SIGTERM`). De `Dockerfile` installeert alle 27 transitieve pakketten uit `requirements.lock` met hash-controle via `pip install --require-hashes --no-deps`.

---

## 2. Laag 1: de 1-seconde-lus (`p1_bridge.py` en AstraMeter)

De Homey Energy Dongle (met Local API ingeschakeld) opent een lokale WebSocket (`ws://<dongle-ip>/ws`) die continu rauwe DSMR-telegrammen streamt.

### 2.1 Telegrammen opbouwen en CRC16-IBM controleren

WebSocket-pakketten kunnen op willekeurige plekken zijn opgeknipt. `DsmrStreamBuffer` in [p1_bridge.py](../src/venuspilot/p1_bridge.py) verwerkt ze in vier stappen:

1. Binnenkomende chunks worden direct als `bytearray` gebufferd (zonder vroegtijdige `decode(..., errors="ignore")`), met `max_size = 65536` op `websockets.connect`.
2. Alle volledige telegrammen worden uitgesneden van `b"/"` tot en met `b"!"` plus 4 hex-bytes.
3. Pas na het uitlezen wordt de buffer afgeknipt als hij boven `32 KiB` uitkomt. Daarbij blijft hoogstens een begrensd stuk over vanaf een latere `b"/"` met index `> 0`. Bij ruis zonder `b"!"` wordt de buffer helemaal geleegd om geheugenlekken (OOM) te voorkomen.
4. Elk frame met een non-ASCII byte (`>= 0x80`) wordt al vóór de CRC16-check afgekeurd, zodat bit-flips niet stilletjes verdwijnen. Daarna berekent de code CRC16-IBM (`poly = 0xA001`, init `0x0000`) over de rauwe bytes van `b"/"` t/m `b"!"` en decodeert pas bij een geldige checksum als ASCII. Foute telegrammen worden weggegooid en verhogen de teller `crc_errors` of `non_ascii_errors`.

### 2.2 Gesaldeerd netto totaalvermogen en kWh-tellers

Slimme 3-fasenmeters geven zowel losse fasevermogens (`21.7.0`, `41.7.0`, `61.7.0`) als het al door de meter gesaldeerde totaalvermogen door. `parse_dsmr_telegram()` gebruikt alleen de totaalregisters:

```math
P_{\text{net}} = \big(\text{OBIS } \texttt{1-0:1.7.0} - \text{OBIS } \texttt{1-0:2.7.0}\big) \times 1000\text{ W}
```

- Positief (`+`): netto afname uit het net (het huis vraagt stroom).
- Negatief (`-`): netto teruglevering naar het net (zonoverschot).
- Telegrammen met $`\vert{}P_{\text{net}}\vert{} > 30\,000\text{ W}`$ (instelbaar via `max_plausible_power_w`, grofweg 3×25 A plus marge) of ontbrekende totaalregisters worden afgekeurd. Er wordt nooit teruggevallen op het optellen van losse fasen.
- De cumulatieve kWh-tellers (`1.8.1`, `1.8.2`, `2.8.1`, `2.8.2`) worden meegeparsed en via `/api/p1` aangeboden. Bij het afsluiten van elk kwartier berekent `venuspilot` de exacte `grid_avg_w` primair uit de tellerdelta over monotonische tijd ($`\Delta t_s`$, zodat NTP-sprongen geen invloed hebben):

  ```math
  \Delta E_{\text{net}} = (1.8.1 + 1.8.2 - 2.8.1 - 2.8.2)_{\text{eind}} - (1.8.1 + 1.8.2 - 2.8.1 - 2.8.2)_{\text{start}}, \quad P_{\text{grid,avg}} = \Delta E_{\text{net}} \cdot \frac{3\,600\,000}{\Delta t_s}\text{ W}
  ```

  Die tellerdelta wordt alleen gebruikt als $`720\text{ s} \le \Delta t_s \le 960\text{ s}`$, het sluitmoment binnen `±90 s` van `slot_start + 15 min` valt en $`\vert{}\Delta E_{\text{net}}\vert{} \le 10\text{ kWh}`$. Anders valt `QuarterAccumulator` terug op het gemiddelde van de 30s-samples.

### 2.3 Verouderde data, reconnects en logging

- **Monotonische leeftijd (`age_s`):** `BridgeState` meet de leeftijd van het laatste DSMR-telegram met `time.monotonic()`. Een NTP-kloksprong achteruit kan verouderde data daardoor niet kunstmatig actueel houden voor AstraMeter.
- **Receive timeout:** Komt er langer dan `max(30 s, 2 × stale_after_s)` niets binnen (bijvoorbeeld bij een half-open TCP-socket na een herstart van de dongle), dan wordt de WebSocket verbroken en opnieuw opgezet met exponentiële backoff (`1 s → 2 s → 4 s → 8 s → 16 s → max 30 s`).
- **Minder logruis:** Uvicorn draait in `p1-bridge` met `access_log=False`, zodat `GET /api/p1` geen 86.400 regels per dag naar de Docker-logs schrijft. `STALE`-overgangen, herstelmeldingen, reconnects en CRC-fouten blijven wel gelogd.
- **Gedrag bij `stale` (> 15 s), instelbaar via `P1_STALE_HTTP_MODE`:**
  - `503` (standaard): `GET /api/p1` geeft HTTP `503 Service Unavailable`. De verwachting is dat AstraMeter dan stopt met het uitsturen van bevroren wattages. Test dit in Shadow Mode door de dongle kort los te trekken en AstraMeter (`:52500`) en de Marstek in de gaten te houden.
  - `zero` (fallback): houdt AstraMeter bij een `503` toch zijn laatste waarde vast, zet dan `P1_STALE_HTTP_MODE=zero` in `.env`. `/api/p1` geeft bij `stale` dan HTTP `200` terug met `{"power_w": 0.0, "stale": true}`.
  - VenusPilot zelf pollt altijd met `?allow_stale=true`, zodat hij een uitval direct ziet en na `60 s` een melding via Homey stuurt.

---

## 3. Laag 2: data, 2027-tarieven en de 36-uurs LP-planner

### 3.1 Externe databronnen (`fetcher.py`)

| Bron | Endpoint en parameters | Resolutie | Validatie, uitlijning en fallback |
| :--- | :--- | :--- | :--- |
| EPEX-kwartierprijzen | `https://public.api.energyzero.nl/public/v1/prices` (`energyType=ENERGY_TYPE_ELECTRICITY`, `interval=INTERVAL_QUARTER`) | 96 kwartieren/dag (kale EPEX `base`) | Controleert elk item met `math.isfinite()` (losse `null`/`NaN`/`Inf`-waarden worden overgeslagen in plaats van de hele response weg te gooien). Bewaart alle 96 kwartieren van vandaag (`include_past_today=True`), cachet de volledige prijsreeks bij elke verse fetch in SQLite (`cached_price_slots_json`, bij opstarten opgeschoond vanaf vandaag `00:00` en genormaliseerd met `max_quarters=200`) en slaat de laatste volledige dag op als fallback voor `v_end`. Logt het aantal kwartieren per lokale dag en waarschuwt bij een afwijking van `96` (`92`/`100` bij zomer-/wintertijd). Bij uitval valt de code terug op het legacy-endpoint (4×15m expansie). |
| Open-Meteo PV | `https://api.open-meteo.com/v1/forecast` (`minutely_15=global_tilted_irradiance`, `timezone=UTC`, `forecast_days=3`) | 15 min in UTC (`-15 min` uitgelijnd) | Open-Meteo `global_tilted_irradiance` is het gemiddelde over het voorafgaande kwartier (`12:00Z` = `11:45Z–12:00Z`), terwijl EPEX-slots op de start van het kwartier staan (`11:45Z`). `_align_open_meteo_quarter_start()` verschuift elke timestamp daarom `-15 min`, zet `null`/`NaN`/`Inf` om naar `0.0` en cachet verse fetches in SQLite (`cached_pv_forecast_json`). Ruwe voorspelling: $`P_{\text{pv,raw}}(t) = \sum_s \text{GTI}_s(t) \cdot \text{kWp}_s`$. Azimuth bij Open-Meteo: `0 = Zuid`, `-90 = Oost`, `+90 = West`. |
| Homey Insights | `GET /api/manager/insights/log/<quote(uri)>/<quote(id)>/entry?resolution=last7Days` | 1 uur (7d) of live poll | Draait één keer per dag om `03:10` (plus bij koude start). `<uri>` en `<id>` worden percent-encoded met `urllib.parse.quote`. Ondersteunt ISO-8601 strings en integer epoch-milliseconden, waarschuwt als `unit` afwijkt van `"W"`, en vult aan via `INSERT OR IGNORE` en `UPDATE ... WHERE IS NULL`. |

### 3.2 Zonneplan 2027-tariefformule (zonder saldering)

Omdat saldering per 2027 vervalt, rekent VenusPilot met aparte inkoop- en terugleverprijzen. Alle constanten zijn aan te passen in `config.yaml`:

```math
p_{\text{buy}}(t) = (1 + \text{BTW}) \cdot p_{\text{spot}}(t) + c_{\text{inkoop}} + c_{\text{EB}} = 1{,}21 \cdot p_{\text{spot}}(t) + 0{,}1265
```

```math
p_{\text{sell}}(t) = p_{\text{spot}}(t) + c_{\text{bonus}} = p_{\text{spot}}(t) + 0{,}0200
```

- `0,0200` (inkoopvergoeding) en `0,1065` (energiebelasting) zijn al inclusief btw. De factor `1,21` gaat dus alleen over de kale EPEX-prijs.
- Op $`p_{\text{sell}}`$ zit geen `max(0, ...)`-clamp. Zakt de kale EPEX-prijs onder `-€ 0,02/kWh` (bijvoorbeeld `-€ 0,10/kWh`, dus $`p_{\text{sell}} = -€\ 0{,}08/\text{kWh}`$), dan ziet de planner dat terugleveren geld kost en geeft hij voorrang aan het opslaan van zonoverschot.

### 3.3 Accucapaciteitsmodel (geen dubbele DoD)

In [config.py](../src/venuspilot/config.py) wordt onderscheid gemaakt tussen twee waarden:

- `nominal_capacity_kwh = 5.12`: celcapaciteit volgens de datasheet.
- `usable_capacity_kwh = 4.70`: werkelijk AC-ontlaadbare energie bij `800 W` over het bruikbare SoC-bereik (`min_soc_pct = 12%` t/m `max_soc_pct = 100%`).

De accustatus $`e_t`$ in het Linear Program wordt direct in AC-ontlaadbare kWh uitgedrukt ($`e_t \in [0;\; 4{,}70]`$):

```math
e_{\text{usable}}(\text{SoC}) = \text{clip}\!\left(\frac{\text{SoC} - 12}{100 - 12},\; 0,\; 1\right) \cdot 4{,}70
```

```math
e_{t+1} = e_t + \text{RTE} \cdot (c_{\text{grid}, t} + c_{\text{pv}, t}) - d_t
```

Omdat laden direct met `measured_rte` wordt vermenigvuldigd en ontladen $`d_t`$ 1-op-1 van `0..4,70 kWh` afgaat, drukken DoD (88%) en $`\sqrt{\text{RTE}}`$ de bruikbare capaciteit nooit dubbel omlaag.

### 3.4 LP-formulering (`planner.py`, SciPy HiGHS)

Elk kwartier op `:00/:15/:30/:45 + 3s` (en direct bij een EV-event) bouwt `build_plan()` een sparse Linear Program over alle beschikbare kwartieren $`t \in \{0, \dots, N-1\}`$ ($`N \le 144`$, maximaal 36 uur). De oplostijd is ongeveer 2 tot 5 ms.

**Voorspelde stromen per kwartier ($`\Delta t = 0{,}25\text{ u}`$):**
- Huisvraag per dagdeel (lokale tijd `Europe/Amsterdam`): $`L_t = \text{load\_profile\_w}[\text{dagdeel}(t)] \cdot 0{,}25 / 1000`$. De vijf instelbare dagdelen zijn `nacht` (00–07), `ochtend` (07–12), `middag` (12–17), `avondpiek` (17–21) en `late_avond` (21–24). Ontbreekt het profiel, dan valt hij terug op `base_load_w`.
- PV-opwek: $`S_t = (P_{\text{pv,raw}}(t) \cdot \text{pv\_factor}) \cdot 0{,}25 / 1000`$
- Netto huisvraag: $`\text{net\_load}_t = \max(0,\; L_t - S_t)`$
- PV-overschot: $`\text{pv\_surplus}_t = \max(0,\; S_t - L_t)`$

**Vier beslisvariabelen per kwartier $`t`$ (plus optionele slack $`s \ge 0`$ bij `balancing_soft`):**
1. $`c_{\text{grid}, t} \in [0,\; P_{\text{chg,max}} \cdot 0{,}25]`$: AC-energie geladen uit het net (kWh).
2. $`c_{\text{pv}, t} \in [0,\; \min(P_{\text{chg,max}} \cdot 0{,}25,\; \text{pv\_surplus}_t)]`$: AC-energie geladen uit eigen zonoverschot (kWh).
3. $`d_t \in [0,\; \min(P_{\text{dis,max}} \cdot 0{,}25,\; \text{net\_load}_t)]`$: AC-energie ontladen voor huisverbruik (kWh).
4. $`e_{t+1} \in [0,\; E_{\text{usable}}]`$: AC-ontlaadbare accu-inhoud aan het eind van kwartier $`t`$ (kWh).

**Beperkingen:**
- Energiebalans: $`e_{t+1} - e_t - \text{RTE}\cdot c_{\text{grid}, t} - \text{RTE}\cdot c_{\text{pv}, t} + d_t = 0`$, met $`e_0 = e_{\text{usable}}(\text{SoC}_{\text{nu}})`$.
- Laadvermogenslimiet: $`c_{\text{grid}, t} + c_{\text{pv}, t} \le P_{\text{chg,max}} \cdot 0{,}25`$.
- Beveiliging tegen tegelijk laden en ontladen (`d_t = 0`): bij extreem negatieve inkoopprijzen (binnen de EPEX-vloer van `-€ 0,50/kWh`) kan gelijktijdig $`1/\text{RTE}`$ laden en $`1`$ ontladen wiskundig winstgevend worden zodra:

  ```math
  \text{RTE} < 1 \quad \text{én} \quad \frac{p_{\text{buy}, t} + m_{\text{arb}} + \varepsilon}{\text{RTE}} + (c_{\text{deg}} - p_{\text{buy}, t} + \varepsilon) \le 0
  ```

  Met de standaardwaarden gebeurt dat bij $`p_{\text{buy}, t} \le -€\ 0{,}349/\text{kWh}`$. Voor zulke kwartieren zet de LP de bovengrens van $`d_t`$ op `0`, zodat $`c_{\text{grid}}`$ zuiver laadt en $`e_{t+1}`$ en `42011 TARGET_SOC` kloppen.

**Doelfunctie (energiekosten plus slijtage minimaliseren):**
Door $`g_{\text{imp}, t} = \text{net\_load}_t - d_t + c_{\text{grid}, t}`$ en $`g_{\text{exp}, t} = \text{pv\_surplus}_t - c_{\text{pv}, t}`$ te substitueren en constante termen weg te laten, ontstaat een altijd-begrensd LP, ook bij `-€ 0,50/kWh`:

```math
\min \sum_{t=0}^{N-1} \Big( (p_{\text{buy}, t} + m_{\text{arb}} + \varepsilon)\, c_{\text{grid}, t} + (p_{\text{sell}, t} + \varepsilon)\, c_{\text{pv}, t} + (c_{\text{deg}} - p_{\text{buy}, t} + \varepsilon)\, d_t \Big) - v_{\text{end}} \cdot e_N + 10{,}0 \cdot s
```

Met de standaardparameters:
- $`c_{\text{deg}} = €\ 0{,}06/\text{kWh}`$: afschrijving van de batterij, alleen over ontladen kWh ($`d_t`$).
- $`m_{\text{arb}} = €\ 0{,}02/\text{kWh}`$ (`min_arbitrage_margin_eur`): extra marge, alleen op netladen (`c_grid`, AC-in). Bij `RTE = 0,80` komt dat neer op `€ 0,02 / 0,80 = € 0,025/kWh` per ontladen kWh. Op PV-opslag (`c_pv`) zit deze marge niet.
- $`\varepsilon = €\ 0{,}001/\text{kWh}`$ (`tie_breaker`): voorkomt willekeurige stromen bij exact gelijke prijzen.
- $`v_{\text{end}}`$: conservatieve restwaarde over de laatste volledige kalenderdag ($`\ge 92`$ kwartieren) in de horizon. Heeft geen enkele dag in de horizon minstens 92 kwartieren, dan valt VenusPilot eerst terug op de laatst gecachte volledige dag uit SQLite (`last_full_day_buy_prices`), en pas daarna op de beschikbare kwartieren (met een `WARNING`):

  ```math
  p_{\text{floor}} = c_{\text{inkoop}} + c_{\text{EB}} = 0{,}1265 \quad (p_{\text{spot}} = 0)
  ```

  ```math
  v_{\text{end}} = \max\!\left(0,\; \min\!\left(\max(\bar{p}_{\text{buy,laatste dag}},\; p_{\text{floor}}) - c_{\text{deg}},\; \frac{\max(P_{10,\text{laatste dag}},\; p_{\text{floor}}) + m_{\text{arb}}}{\text{RTE}}\right)\right)
  ```

  Door `max(avg_last_day, p_floor)` blijft $`v_{\text{end}}`$ ook op negatieve stormdagen positief (`€ 0,0665/kWh`), terwijl de bovengrens voorkomt dat de accu aan het eind van de horizon uit het net laadt op gewone prijzen zonder bewezen piek erna.
- Continuïteit, invoervalidatie en foutfallback: `build_plan()` valideert eindigheid op SoC, `measured_rte` ($`[0{,}5;\; 1{,}0]`$), `pv_factor` en verbruiksprofiel; `allow_grid_export_arbitrage=True` wordt fail-closed geweigerd door `PlannerConfig`. `_normalize_contiguous_slots()` rondt timestamps binnen `±5 s` af naar exacte kwartiergrenzen (scheve timestamps worden met waarschuwing gedropt), verwijdert dubbele timestamps en niet-eindige prijzen, vult een gat van `1–2` kwartieren op via forward-fill (zonder laadblokken over het gat te plakken) en kapt de horizon af vóór een gat van `>= 3` kwartieren. Faalt `linprog` toch, dan schakelt `scheduler.py` terug naar `ONTLADEN` met een melding via Homey.

**Break-even bij `RTE = 0.80`:**
- Netladen loont pas als de latere piekprijs hoger is dan:

  ```math
  p_{\text{piek}} > \frac{p_{\text{buy}} + 0{,}02}{0{,}80} + 0{,}06 \quad (\text{bijv. laden op } €\,0{,}20 \implies \text{piek} > €\,0{,}335)
  ```

- PV-opslag loont zodra de latere inkoopprijs hoger is dan:

  ```math
  p_{\text{piek}} > \frac{p_{\text{sell}}}{0{,}80} + 0{,}06 \quad (\text{bijv. teruglevering } €\,0{,}10 \implies \text{piek} > €\,0{,}185)
  ```

### 3.5 Horizon vóór en ná ~13:05 CET

- **Vóór ~13:05 CET (`tomorrow_available = False`):** de prijzen van morgen zijn nog niet bekend. VenusPilot kopieert vandaag nooit als schatting, maar plant over de resterende kwartieren van vandaag. Zowel $`v_{\text{end}}`$ als de piekdetectie blijven daarbij gebaseerd op alle 96 kwartieren van vandaag, zodat de drempels niet gedurende de dag verschuiven.
- **Vanaf ~13:05 CET (`tomorrow_available = True`):** zodra EnergyZero de 96 kwartierprijzen van morgen publiceert, springt de horizon van ~44 naar ~140 kwartieren. In [scheduler.py](../src/venuspilot/scheduler.py) wordt bij die overgang één compacte `HORIZON-SPRONG SNAPSHOT` gelogd met de stand vlak ervoor (`VOOR`) en direct erna (`NA`), inclusief `v_end`, aantallen blokken en de eerste 8 standen met reden.

---

## 4. Operationeel beheer, veiligheid en rapportage

- **Modbus TCP (`modbus.py`):** draait met `timeout=2.0`, `retries=0`, `reconnect_delay=0` (zodat `pymodbus` niet stil op de achtergrond herverbindt zonder opnieuw `SO_KEEPALIVE=1`, `TCP_KEEPIDLE=30`, `TCP_KEEPINTVL=10`, `TCP_KEEPCNT=3` in te stellen en de register-cache te legen), per-register write-on-change en een drift circuit breaker (open na 3 mislukte read-backs, 60 min pauze). `POST /api/override` weigert `mode="EV-PAUZE"` en `mode="LADEN"` met `charge_power_w=0` met HTTP `422`.
- **Interne watchdog & liveness (`scheduler.py`):** `/health` en `_watchdog_loop` bewaken `last_poll_attempt_at` én `last_plan_attempt_at` (beide altijd bijgewerkt in `finally:`), zodat een tijdelijk onbereikbare Marstek of tijdelijke SQLite/LP-fout geen `SIGTERM` crash-loop veroorzaakt, terwijl een echt vastgelopen event loop na 5 min netjes herstart.
- **SQLite-cache, dagelijkse backup & CLI-rapport (`storage.py`, `cli.py`):**
  - Verse EPEX-prijzen en PV-forecasts worden eenmalig per fetch in `calibration_state` gecachet (`cached_price_slots_json` / `cached_pv_forecast_json`), zodat container-herstarts tijdens een API-storing op de bewaarde 36-uurshorizon kunnen doorplannen.
  - Operationele dagtellers (`modbus_writes`, `bms_glitches`, `p1_stale_seconds`) worden per lokale kalenderdag in `daily_counters_json` bijgehouden, bij kwartier-rollover en `stop()` geflusht en om `03:15` vastgelegd in `daily_summary`.
  - Om `03:20` lokaal maakt VenusPilot op een worker-thread via een aparte `PRAGMA query_only = ON`-connectie een atomaire backup (`.tmp` → `os.replace`) in `/data/backups/venuspilot-YYYY-MM-DD.db` met 7 dagen retentie.
  - `python -m venuspilot.cli report --days 7` toont per dag en als totaal/gemiddelde de bruto en netto besparing (na `€ 0,06/kWh`), geladen/ontladen kWh, echte Modbus-writes, BMS-glitches, P1-stale-seconden en actuele kalibratiewaarden.
- **Homey `/schedule`-widget (`static/schedule.html`):** haalt alle gegevens in één request op via `GET /api/schedule` (incl. `dry_run`, `ev_charging`, `override_active`, `circuit_breaker_open`, `load_profile_w` en `days_since_balance`), tekent een vloeiende verwachte SoC-lijn met `document.createElementNS` (nul `innerHTML`) en toont actieve statusbadges zoals `SHADOW MODE`, `EV-PAUZE`, `OVERRIDE` en `Modbus Circuit Breaker OPEN`.
- **CI (`.github/workflows/ci.yml`):** verifieert bij elke push op `ubuntu-latest` (`linux/amd64`, Python 3.12) de lockfile met `--require-hashes --no-deps`, `compileall`, `ruff check`, `config/config.yaml.example`, Markdown-tabellen, GitHub-veilige MathJax-syntax en `pytest -v`.
