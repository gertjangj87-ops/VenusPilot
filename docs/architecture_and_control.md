# VenusPilot — Diepgaande Documentatie van de Aansturing

Dit document beschrijft op technisch detailniveau hoe de volledige aansturing van de **Marstek Venus E 3.0** werkt: van de 1-seconde DSMR-stroom via **p1-bridge** en **AstraMeter**, tot het 15-minuten Linear Program (LP) in **VenusPilot**, de **Modbus TCP (:502)** registervolgordes, de veiligheidsmechanismen (watchdogs, celbalancering, EV-debounce/timeout) en de zelfkalibrerende SQLite-lus.

---

## 1. Drielagen-architectuur & Scheiding van Protocollen

De stabiliteit van het systeem rust op een strikte scheiding tussen **operationele nul-op-de-meter-regeling (~1 s)** en **strategische prijs- en accuplanning (15 min)**:

```mermaid
flowchart TD
    Dongle["Homey Energy Dongle (DSMR 5.0 WebSocket)"] -->|"1 Hz raw DSMR chunks"| Bridge["p1-bridge (Docker, 0.0.0.0:8081)"]
    Bridge -->|"GET 127.0.0.1:8081/api/p1 (stale: 503 of 0W)"| Astra["AstraMeter (Docker, network_mode: host)"]
    Astra -->|"UDP virtuele Marstek CT002 (~0,6-1,0 s)"| Marstek["Marstek Venus E 3.0 (LAN UTP, V144+)"]

    Bridge -->|"GET http://p1-bridge:8081/api/p1 (30s poll + kWh-tellerdelta)"| VP["VenusPilot (Docker :8080 + SQLite WAL)"]
    EZ["EnergyZero Public v1 (96 kwartierprijzen/dag)"] -->|"EPEX 15m (uurs + >13:05 CET)"| VP
    OM["Open-Meteo (minutely_15 GTI, -15m uitgelijnd)"] -->|"PV-forecast 15m (uurs)"| VP
    VP <-->|"Modbus TCP :502 (Unit ID 1, enkele socket + Lock)"| Marstek

    Homey["Homey Pro / Self-Hosted (Local API Bearer)"] -->|"POST /api/ev & /api/override (API-key/token)"| VP
    Homey -->|"GET Insights 7d (03:10, URL-encoded) + optioneel live PV / EV-poll"| VP
    VP -->|"PUT 7 AVD-capabilities (60s + bij moduswissel)"| Homey
    VP -->|"GET /webhook?event=...&tag=... (30m cooldown)"| Homey
    Homey -.->|"Dashboard iframe /schedule (lokaal LAN / Tailscale)"| VP
```

### Waarom twee protocollen elkaar niet bijten

| Laag | Component | Frequentie | Protocol | Verantwoordelijkheid |
| :--- | :--- | :--- | :--- | :--- |
| **Operationeel (snel)** | `p1-bridge` + `astrameter` | `1 Hz` / `~0,6–1,0 s` | WebSocket → HTTP JSON → **UDP** | Vertaalt het gesaldeerde P1-netvermogen naar een virtuele CT002-meter. De Marstek regelt in eigen *Zelfconsumptie*-stand zelf bliksemsnel op 0 W. |
| **Tactisch & strategisch** | `venuspilot` | `30 s` poll / `15 min` plan | **Modbus TCP (:502)** | Bepaalt per kwartier *of* de Marstek mag ontladen, moet vasthouden, of geforceerd moet netladen — en bewaakt de accu met read-back & watchdogs. Kwartiergemiddelde `grid_avg_w` wordt bij kwartierafsluiting primair uit de cumulatieve DSMR kWh-tellerdelta berekend (met 30s-samples als fallback). |
| **Presentatie & events** | `Homey` | `60 s` + event-driven | Homey Local REST API | Toont 7 kerngetallen + Insights, verstuurt push-alerts en meldt direct start/stop van de EV-laadpaal. |

* **Procesisolatie:** `p1-bridge` draait in een eigen container op dezelfde `venuspilot:local` image (`command: python -m venuspilot.p1_bridge`). Herstarts of deploys van `venuspilot` raken AstraMeter's 1-seconde-lus dus niet.
* **Netwerk, Docker & log-rotatie:** `astrameter` draait op `network_mode: host` (verplicht voor Marstek UDP-broadcast discovery) met `command: ["astrameter", "-c", "/config/config.ini"]` en `DASHBOARD_ALLOW_WRITE = False` in `config.ini`. `p1-bridge` bindt op `0.0.0.0:8081`, publiceert uitsluitend `127.0.0.1:8081:8081` voor `astrameter`, en is intern bereikbaar via `http://p1-bridge:8081/api/p1`. Alle 3 services draaien met Docker log-rotatie (`max-size: 10m`, `max-file: 5`), en `p1-bridge` + `venuspilot` hebben een echte Docker `healthcheck` op `/health` (plus gepinde `requirements.lock`).

---

## 2. Laag 1 — Operationele 1-Seconde Lus (`p1_bridge.py` × AstraMeter)

De Homey Energy Dongle (met **Local API** ingeschakeld) opent een lokale WebSocket (`ws://<dongle-ip>/ws`) die continu rauwe DSMR-telegrammen streamt.

### 2.1 Frame-herassemblage en CRC16-IBM validatie
WebSocket-pakketten kunnen willekeurig zijn opgeknipt. `DsmrStreamBuffer` in [p1_bridge.py](../src/venuspilot/p1_bridge.py):
1. Buffert binnenkomende ASCII-chunks (non-ASCII bytes worden veilig genegeerd).
2. Snijdt eerst **alle volledige telegrammen** uit van `/` tot en met `!<4 hex-tekens>`.
3. Knipt pas **ná** het uitlezen hard af zodra de buffer boven `32 KiB` komt (bewaart hoogstens een begrensde staart vanaf een latere `/` met index `> 0`, en leegt volledig als er alleen ruis zonder `!` staat — voorkomt onbegrensde geheugengroei/OOM).
4. Berekent **CRC16-IBM** (`poly = 0xA001`, init `0x0000`) over alle bytes van `/` t/m `!` (inclusief). Bij een checksum-mismatch wordt het telegram direct verworpen en wordt de `crc_errors`-teller verhoogd (voorkomt dat verminkte Watt-pieken de Marstek in worden gestuurd).

### 2.2 Strikt gesaldeerd netto totaalvermogen & DSMR kWh-tellers
Slimme 3-fasenmeters geven zowel losse fasevermogens (`21.7.0`, `41.7.0`, `61.7.0`) als het direct door de meter gesaldeerde totaalvermogen door. `parse_dsmr_telegram()` gebruikt **uitsluitend** de totaalregisters:

$$P_{\text{net}} = \big(\text{OBIS } \texttt{1-0:1.7.0} - \text{OBIS } \texttt{1-0:2.7.0}\big) \times 1000\text{ W}$$

* Positief (`+`): netto afname uit het net (huis vraagt stroom).
* Negatief (`-`): netto teruglevering naar het net (PV-overschot).
* Ontbreekt `1-0:1.7.0` of `1-0:2.7.0`, dan wordt het telegram verworpen — er wordt **nooit** stilzwijgend teruggevallen op het optellen van losse fasen.
* Daarnaast worden de cumulatieve kWh-tellers (`1.8.1`, `1.8.2`, `2.8.1`, `2.8.2`) meegeparsed en via `/api/p1` aangeboden. Bij het afsluiten van elk kwartier berekent `venuspilot` de exacte `grid_avg_w` primair uit de tellerdelta (geschaald op de werkelijk verstreken tijd $\Delta t_s$, met rollover-overdracht naar het nieuwe kwartier):
  $$\Delta E_{\text{net}} = (1.8.1 + 1.8.2 - 2.8.1 - 2.8.2)_{\text{eind}} - (1.8.1 + 1.8.2 - 2.8.1 - 2.8.2)_{\text{start}}, \quad P_{\text{grid,avg}} = \Delta E_{\text{net}} \cdot \frac{3\,600\,000}{\Delta t_s}\text{ W}$$
  Ontbreken de tellers, beslaat het kwartier `< 12 min` ($\Delta t_s < 720\text{ s}$), of is $|\Delta E_{\text{net}}| > 10\text{ kWh}$ (teller-reset), dan valt `QuarterAccumulator` automatisch terug op het gemiddelde van de 30s-samples.

### 2.3 Stale-afhandeling, WebSocket-reconnect & gedempte logging
* **Receive timeout:** Als er langer dan `max(30 s, 2 × stale_after_s)` geen data binnenkomt (bijv. half-open TCP-socket na herstart van de dongle), wordt de WebSocket actief afgebroken en opnieuw opgezet met exponentiële backoff (`1 s → 2 s → 4 s → 8 s → 16 s → max 30 s`).
* **Gedempte access-logging:** Uvicorn draait in `p1-bridge` met `access_log=False`, zodat `GET /api/p1` geen 86.400 regels/dag in de Docker-logs schrijft. `STALE`-overgangen, herstelmeldingen, reconnects en CRC-fouten blijven wél zichtbaar gelogd.
* **Gedrag bij `stale` (> 15 s) — configureerbaar via `P1_STALE_HTTP_MODE`:**
  * `503` *(default)*: `GET /api/p1` geeft **HTTP `503 Service Unavailable`**. Het verwachte gedrag is dat AstraMeter bij een `503` stopt met uitsturen van bevroren Wattages; **verifieer dit tijdens Shadow Mode live** door de dongle kort los te trekken en AstraMeter (`:52500`) + Marstek te controleren.
  * `zero` *(snelle fallback)*: Als AstraMeter bij een `503` toch zijn laatste cachewaarde blijkt vast te houden, zet dan `P1_STALE_HTTP_MODE=zero` in `.env` — `/api/p1` geeft dan bij `stale` HTTP `200` met `{"power_w": 0.0, "stale": true}` terug.
  * VenusPilot zelf pollt altijd met `?allow_stale=true` zodat hij het uitvalmoment direct ziet en na `60 s` een Homey-alert stuurt.

---

## 3. Laag 2 — Data, 2027 Tarieven & 36-Uurs LP-Planner

### 3.1 Externe data-ophaler (`fetcher.py`)

| Databron | Endpoint & parameters | Resolutie | Validatie, uitlijning & fallback |
| :--- | :--- | :--- | :--- |
| **EPEX kwartierprijzen** | `https://public.api.energyzero.nl/public/v1/prices` (`energyType=ENERGY_TYPE_ELECTRICITY`, `interval=INTERVAL_QUARTER`) | **96 kwartieren/dag** (kale EPEX `base`) | Behoudt alle 96 kwartieren van vandaag (`include_past_today=True`) als volledige-dag referentie voor `v_end` en piekdetectie. Logt het aantal kwartieren per lokale dag en waarschuwt bij afwijking van `96` (`92`/`100` bij DST). Faalt dit endpoint of levert het uren, dan valt VenusPilot terug op het legacy-endpoint (4×15m expansie met warning). |
| **Open-Meteo PV** | `https://api.open-meteo.com/v1/forecast` (`minutely_15=global_tilted_irradiance`, `timezone=UTC`, `forecast_days=3`) | **15 min** in UTC (`-15 min` uitgelijnd) | Open-Meteo `global_tilted_irradiance` is het gemiddelde over het **voorafgaande** kwartier (`12:00Z` = `11:45Z–12:00Z`), terwijl EPEX-slots op kwartier**start** staan (`11:45Z`). `_align_open_meteo_quarter_start()` verschuift elke Open-Meteo timestamp daarom met **`-15 min`** zodat PV en EPEX exact hetzelfde kwartier beschrijven. Ruwe voorspelling: $P_{\text{pv,raw}}(t) = \sum_s \text{GTI}_s(t) \cdot \text{kWp}_s$. Open-Meteo `azimuth`: `0 = Zuid`, `-90 = Oost`, `+90 = West`. |
| **Homey Insights** | `GET /api/manager/insights/log/<quote(uri)>/<quote(id)>/entry?resolution=last7Days` | 1 uur (7d) of live poll | 1×/dag om `03:10` (plus koude start). `<uri>` en `<id>` worden percent-encoded (`urllib.parse.quote`). Uurdata wordt via `INSERT OR IGNORE` + `UPDATE ... WHERE grid_avg_w/pv_actual_w IS NULL` ge-backfilled zodat eigen 15m-metingen nooit worden overschreven. |

### 3.2 Zonneplan 2027 tariefformule (zonder saldering)
Omdat saldering per 2027 vervalt, rekent VenusPilot direct met aparte inkoop- en terugleverprijzen (alle constanten instelbaar in `config.yaml`):

$$p_{\text{buy}}(t) = (1 + \text{BTW}) \cdot p_{\text{spot}}(t) + c_{\text{inkoop}} + c_{\text{EB}} = 1{,}21 \cdot p_{\text{spot}}(t) + 0{,}1265$$

$$p_{\text{sell}}(t) = p_{\text{spot}}(t) + c_{\text{bonus}} = p_{\text{spot}}(t) + 0{,}0200$$

* `0,0200` (inkoopvergoeding) en `0,1065` (energiebelasting) zijn al **inclusief btw**, dus `1,21` wordt uitsluitend op de kale EPEX-prijs toegepast.
* Op $p_{\text{sell}}$ zit **geen** `max(0, ...)`-clamp: wanneer de kale EPEX-prijs zakt onder `-€ 0,02/kWh` (bijv. `-€ 0,10/kWh` → $p_{\text{sell}} = -€\ 0{,}08/\text{kWh}$), ziet de planner dat terugleveren geld kost en geeft hij prioriteit aan het opslaan van PV-overschot in de accu.

### 3.3 Fysiek accucapaciteitsmodel (geen dubbele DoD)
In [config.py](../src/venuspilot/config.py) maken we strikt onderscheid tussen:
* `nominal_capacity_kwh = 5.12` (celcapaciteit volgens datasheet)
* `usable_capacity_kwh = 4.70` (werkelijk AC-ontlaadbare energie bij `800 W` over het bruikbare SoC-bereik `min_soc_pct = 12%` t/m `max_soc_pct = 100%`).

De accustatus $e_t$ in het Linear Program wordt **direct in AC-ontlaadbare kWh** gemodelleerd ($e_t \in [0;\; 4{,}70]$):

$$e_{\text{usable}}(\text{SoC}) = \text{clip}\!\left(\frac{\text{SoC} - 12}{100 - 12},\; 0,\; 1\right) \cdot 4{,}70$$

$$e_{t+1} = e_t + \text{RTE} \cdot (c_{\text{grid}, t} + c_{\text{pv}, t}) - d_t$$

Doordat laden direct met `measured_rte` vermenigvuldigt en ontladen $d_t$ 1-op-1 aftrekt van `0..4,70 kWh`, drukken DoD (88%) en $\sqrt{\text{RTE}}$ de bruikbare capaciteit nooit dubbel omlaag.

### 3.4 Exacte LP-formulering (`planner.py`, SciPy HiGHS)
Elk kwartier op `:00/:15/:30/:45 + 3s` (en direct bij een EV-event) bouwt `build_plan()` een sparse Linear Program over alle beschikbare kwartieren $t \in \{0, \dots, N-1\}$ ($N \le 144$, d.w.z. max. 36 uur; oplostijd ~2–5 ms).

**Voorspelde stromen per kwartier ($\Delta t = 0{,}25\text{ u}$):**
* Huisvraag per dagdeel (lokale tijd `Europe/Amsterdam`): $L_t = \text{load\_profile\_w}[\text{dagdeel}(t)] \cdot 0{,}25 / 1000$ (5 configureerbare dagdelen: `nacht` 00–07, `ochtend` 07–12, `middag` 12–17, `avondpiek` 17–21, `late_avond` 21–24; valt bij ontbrekend profiel terug op `base_load_w`).
* PV-opwek: $S_t = (P_{\text{pv,raw}}(t) \cdot \text{pv\_factor}) \cdot 0{,}25 / 1000$
* Netto huisvraag: $\text{net\_load}_t = \max(0,\; L_t - S_t)$
* PV-overschot: $\text{pv\_surplus}_t = \max(0,\; S_t - L_t)$

**4 beslisvariabelen per kwartier $t$ (plus optionele slack $s \ge 0$ bij `balancing_soft`):**
1. $c_{\text{grid}, t} \in [0,\; P_{\text{chg,max}} \cdot 0{,}25]$ — AC-energie geladen uit het net (kWh)
2. $c_{\text{pv}, t} \in [0,\; \min(P_{\text{chg,max}} \cdot 0{,}25,\; \text{pv\_surplus}_t)]$ — AC-energie geladen uit eigen PV-overschot (kWh)
3. $d_t \in [0,\; \min(P_{\text{dis,max}} \cdot 0{,}25,\; \text{net\_load}_t)]$ — AC-energie ontladen voor huisverbruik (kWh)
4. $e_{t+1} \in [0,\; E_{\text{usable}}]$ — AC-ontlaadbare accu-inhoud aan het eind van kwartier $t$ (kWh)

**Beperkingen & extreme-negatieve-prijs guard:**
* Energiebalans (gelijkheid): $e_{t+1} - e_t - \text{RTE}\cdot c_{\text{grid}, t} - \text{RTE}\cdot c_{\text{pv}, t} + d_t = 0$ (met $e_0 = e_{\text{usable}}(\text{SoC}_{\text{nu}})$)
* Laadvermogenslimiet (ongelijkheid): $c_{\text{grid}, t} + c_{\text{pv}, t} \le P_{\text{chg,max}} \cdot 0{,}25$
* **Simultaan laden/ontladen guard (`d_t = 0`):** Binnen de EPEX-vloer (`-€ 0,50/kWh`) kan bij extreem negatieve inkoopprijzen gelijktijdig $1/\text{RTE}$ laden en $1$ ontladen wiskundig winstgevend worden zodra:
  $$\text{RTE} < 1 \quad \text{én} \quad \frac{p_{\text{buy}, t} + m_{\text{arb}} + \varepsilon}{\text{RTE}} + (c_{\text{deg}} - p_{\text{buy}, t} + \varepsilon) \le 0$$
  *(Bij defaults is dat $p_{\text{buy}, t} \le -€\ 0{,}349/\text{kWh}$.)* Voor zulke kwartieren zet de LP de bovengrens van $d_t$ expliciet op `0`, zodat $c_{\text{grid}}$ zuiver laadt en $e_{t+1}$ / `42011 TARGET_SOC` nooit vervuild raken.

**Doelfunctie (minimaliseer totale energiekosten + cyclusslijtage):**
Door $g_{\text{imp}, t} = \text{net\_load}_t - d_t + c_{\text{grid}, t}$ en $g_{\text{exp}, t} = \text{pv\_surplus}_t - c_{\text{pv}, t}$ exact te substitueren (en constante termen weg te laten) ontstaat een altijd-begrensd LP — ook bij de EPEX-vloer van `-€ 0,50/kWh`:

$$\min \sum_{t=0}^{N-1} \Big( (p_{\text{buy}, t} + m_{\text{arb}} + \varepsilon)\, c_{\text{grid}, t} + (p_{\text{sell}, t} + \varepsilon)\, c_{\text{pv}, t} + (c_{\text{deg}} - p_{\text{buy}, t} + \varepsilon)\, d_t \Big) - v_{\text{end}} \cdot e_N + 10{,}0 \cdot s$$

Met de standaardparameters:
* $c_{\text{deg}} = €\ 0{,}06/\text{kWh}$ batterij-afschrijving (uitsluitend op ontladen kWh $d_t$).
* $m_{\text{arb}} = €\ 0{,}02/\text{kWh}$ (`min_arbitrage_margin_eur`): extra veiligheidsmarge **uitsluitend op netladen (`c_grid`, AC-in)** — effectief komt dat bij `RTE = 0,80` neer op `€ 0,02 / 0,80 = € 0,025/kWh` marge per ontladen kWh. Op PV-opslag (`c_pv`) wordt deze marge niet toegepast.
* $\varepsilon = €\ 0{,}001/\text{kWh}$ (`tie_breaker`): voorkomt willekeurige stromen bij exact gelijke prijzen.
* $v_{\text{end}}$: **volledige-dag geankerde, conservatieve restwaarde** over de laatste volledige kalenderdag ($\ge 92$ kwartieren) in de horizon (geen intraday drift doordat alle 96 kwartieren van die dag meetellen):
  $$p_{\text{floor}} = c_{\text{inkoop}} + c_{\text{EB}} = 0{,}1265 \quad (p_{\text{spot}} = 0)$$
  $$v_{\text{end}} = \max\!\left(0,\; \min\!\left(\bar{p}_{\text{buy,laatste dag}} - c_{\text{deg}},\; \frac{\max(P_{10,\text{laatste dag}},\; p_{\text{floor}}) + m_{\text{arb}}}{\text{RTE}}\right)\right)$$
  Hierdoor triggert $v_{\text{end}}$ nooit fantoom-netladen op gewone prijzen aan het einde van de horizon zonder bewezen piek erna, blijft netladen bij negatieve spotprijzen ($p_{\text{buy}} < 0{,}1265$) wél toegestaan, en zakt $v_{\text{end}}$ op stormdagen niet naar `0`.

**Economische break-even die hier direct uit volgt (bij `RTE = 0.80`):**
* **Netladen** loont pas als de latere piekprijs voldoet aan:
  $$p_{\text{piek}} > \frac{p_{\text{buy}} + 0{,}02}{0{,}80} + 0{,}06 \quad (\text{bijv. laden op } €\,0{,}20 \implies \text{piek} > €\,0{,}335)$$
* **PV-opslag** loont al zodra de latere inkoopprijs voldoet aan:
  $$p_{\text{piek}} > \frac{p_{\text{sell}}}{0{,}80} + 0{,}06 \quad (\text{bijv. teruglevering } €\,0{,}10 \implies \text{piek} > €\,0{,}185)$$

### 3.5 Horizon vóór en ná ~13:05 CET (geen nep-morgen)
* **Vóór ~13:05 CET (`tomorrow_available = False`):** De EPEX-prijzen van morgen zijn nog niet gepubliceerd. VenusPilot kopieert **nooit** vandaag als schatting, maar plant over de resterende kwartieren van vandaag met $v_{\text{end}}$ en piekdetectie geankerd op alle 96 kwartieren van vandaag (zero intraday drift).
* **Vanaf ~13:05 CET (`tomorrow_available = True`):** Zodra EnergyZero de 96 kwartierprijzen van morgen vrijgeeft, springt de horizon van ~44 naar ~140 kwartieren. In [scheduler.py](../src/venuspilot/scheduler.py) wordt bij deze overgang automatisch één compacte **`HORIZON-SPRONG SNAPSHOT`** gelogd met de stand vlak ervoor (`VOOR`) en direct erna (`NA`), inclusief `v_end`, aantallen blokken en de eerste 8 standen + reden.

### 3.6 Van LP-oplossing naar 4 standen (multi-pass beslislogica + anti-klapper)

1. **Pass 1 — Basisclassificatie (`mode_threshold_kwh = 0,025 kWh` = `100 W` gem. over 15 min) & `balancing_soft`:**
   * Bij **`balancing_soft`** op een korte horizon (waarop 100% niet volledig gehaald kan worden) worden dagpieken toegevoegd aan `blocked_grid_charge_slots` (gebaseerd op de volledige 96-kwartier dagreferentie). Zodra `SoC >= 99%` tijdens `balancing_soft` (zonder PV-overschot `> 100 W` en buiten een piek), houdt Pass 1 `LADEN` over **opeenvolgende kwartieren** vast totdat `BalanceMonitor` de 10-minuten CV-taper afrondt.
   * Als `balancing_hard` actief is op $t = 0$: `NEUTRAAL` wanneer $t$ een piekblok is (zie §4.4), anders `LADEN` op `max_charge_w`.
   * Als $c_{\text{grid}, t} \ge 0{,}025\text{ kWh}$ → **`LADEN`** (doelvermogen afgerond op `50 W`, begrensd op `max_charge_w`).
   * Als $d_t \ge 0{,}025\text{ kWh}$ → **`ONTLADEN`**.
   * Anders → **`NEUTRAAL`**.
   * **EV-bescherming (`ev_block_grid_charging`):** Als `ev_charging == True` op $t = 0$ wordt elke niet-`LADEN`-stand omgezet naar **`EV-PAUZE`**. Met default `ev_block_grid_charging: false` mag de accu op goedkope EV-nachten wél meeladen (`LADEN`); zet `ev_block_grid_charging: true` op een **1-fase aansluiting of gedeelde groep zonder dynamische load-balancing**, zodat ook `LADEN` tijdens EV-laden wordt geblokkeerd naar `EV-PAUZE` (voorkomt overbelasting van de zekering).
   * **Anti-fragmentatie (`min_charge_block_quarters = 2`):** Geïsoleerde 1-kwartier `LADEN`-spikes uit 15m-prijsruis worden onderdrukt naar `NEUTRAAL` (of `EV-PAUZE`), **behalve** bij voortzetting van een lopend `LADEN`-blok (`prev_mode == LADEN`), tijdens `balancing_hard`/`balancing_soft`-taper, of bij negatieve spotprijzen ($p_{\text{buy}} < p_{\text{floor}}$).
2. **Pass 2 — Unmasking van PV-gemaskeerde kwartieren (`net_load_t < 0,025 kWh` én `pv_pred > 0`):**
   * Wanneer de zon een groot deel van het dagdeelverbruik $L_t$ afdekt (`net_load < 100 W` gem., zoals bijv. `PV = 350 W` bij `400 W` verbruik, of `PV = 600 W` om 18:00), blijft $d_t$ in Pass 1 onder de `0,025 kWh`-drempel en kiest Pass 1 `NEUTRAAL` — ook tijdens een dure avondkookpiek.
   * Omdat de Marstek in `ONTLADEN` (*Zelfconsumptie* + AstraMeter) PV-overschot óók gratis opvangt, bepaalt Pass 2 voor elk dergelijk `NEUTRAAL`-kwartier (met `SoC > min_soc + 0,5%`, geen EV-pauze en geen harde balans-piekpauze) de drempelprijs `min_discharge_price` = de laagste `price_buy_eur` van een gepland `ONTLADEN`-kwartier vóór het eerstvolgende `LADEN`-blok of lege accu (of `v_end + c_deg` als er geen is).
   * Zodra `price_buy_eur >= min_discharge_price` **óf** (`SoC >= 95%` én `price_buy_eur > price_sell_eur / RTE + c_deg`), wordt het kwartier omgezet naar **`ONTLADEN`** (met nauwkeurige reden: `"PV laden + stand-by voor piekvraag"` bij PV-overschot, of `"piekvraag dekken bij zon"` bij klein nettotekort).
3. **Pass 2.5 — Cutoff-hysterese (`mode_hysteresis_eur = 0,015`):**
   * Beschermt Modbus-register `44003` (en eventuele EEPROM/relais) tegen kwartier-op-kwartier `NEUTRAAL ↔ ONTLADEN`-klapperen op kleine prijsverschillen. Bepaalt op $t = 0$ de lokale cutoff uit de komende 12 uur (`0,5 * (min(ONTLADEN) + max(NEUTRAAL))`, fallback `v_end + c_deg`); ligt `|p_buy(0) - cutoff| < 0,015`, dan blijft `prev_mode` behouden. Overschrijft **nooit** `EV-PAUZE`, `LADEN`, `balancing_hard` of `min_soc`.
4. **Pass 3 — Crash-vangnet `target_soc_pct` (`42011`) & uitleg:**
   * Voor elk `LADEN`-kwartier wordt gekeken naar de geplande eind-SoC van het aaneengesloten `LADEN`-blok (naar boven afgerond op hele procenten; bij balancering altijd `100%`). Dit getal wordt naar Modbus-register `42011` geschreven.

### 3.7 Toestandsmachine van de 4 standen

```mermaid
stateDiagram-v2
    [*] --> NEUTRAAL : Start / Hold
    NEUTRAAL --> LADEN : Goedkoop netladen of 100%-balans (buiten piek)
    NEUTRAAL --> ONTLADEN : Duur kwartier of PV-unmasking bij piek/volle accu
    ONTLADEN --> NEUTRAAL : Goedkoper blok, min SoC, of harde balans-piekpauze
    LADEN --> NEUTRAAL : Blok klaar, target SoC bereikt, of balans-piekpauze
    LADEN --> ONTLADEN : Direct overgang naar dure piek

    ONTLADEN --> EV_PAUZE : POST /api/ev charging=true (<1s)
    NEUTRAAL --> EV_PAUZE : POST /api/ev charging=true (<1s)
    EV_PAUZE --> ONTLADEN : charging=false (+45s debounce) of 12u timeout -> duur kwartier
    EV_PAUZE --> NEUTRAAL : charging=false (+45s debounce) of 12u timeout -> hold
    EV_PAUZE --> LADEN : Goedkoop netlaadblok start (laden blijft toegestaan)
```

---

## 4. Laag 3 — Marstek Modbus TCP (:502) & Veiligheidsmechanismen

Alle communicatie met de Marstek loopt via **één persistente TCP-verbinding** op poort `502` (**Unit ID `1`**, configureerbaar via `MARSTEK_UNIT_ID`) in [modbus.py](../src/venuspilot/modbus.py), strikt geserialiseerd met een `asyncio.Lock` zodat 30s-polls, moduswissels en read-backs elkaar nooit kruisen.

### 4.1 Hardware-eisen & Registermap (Marstek Venus E 3.0)

> [!IMPORTANT]
> * **Bedraad & Firmware:** Modbus TCP werkt op de Marstek Venus E 3.0 uitsluitend via een **bedrade UTP-kabel vanaf firmware V144+**.
> * **Firmware-hygiëne:** Werk de firmware eenmalig bij naar een stabiele V144+-versie en **update daarna niet blind** (Marstek wil Modbus-registers tussen firmwareversies nog wel eens aanpassen). Optioneel kun je de accu na configuratie in je router van internet isoleren.
> * **Byte-/word-order (32-bits registers):** Standaard Modbus **big-endian bytes, big-endian words (MSW-first)**: `(reg[0] << 16) | reg[1]`.
> * **Celtemperatuur (`35010`):** Bewust weggelaten om de driver slank te houden — bij het 800 W-regime blijft de accu in een normale woonomgeving rond ~30 °C.

#### Leesregisters (elke 30 s gepolld)

| Adres | Type | Schaal | Eenheid | Betekenis |
| :--- | :--- | :--- | :--- | :--- |
| `32100` | `uint16` | `× 0,01` | `V` | Batterijspanning |
| `32101` | `int16` | `× 0,01` | `A` | Batterijstroom (`+` laden / `-` ontladen) |
| `32102–32103` | `int32` | `× 1` | `W` | Batterij DC-vermogen |
| `32104` | `uint16` | `× 1` | `%` | Ruwe State of Charge (gaat door BMS-glitchfilter) |
| `32200` | `uint16` | `× 0,1` | `V` | AC-netspanning |
| `32202–32203` | `int32` | `× 1` | `W` | AC-vermogen omvormer (`+` laden / `-` ontladen; inverteerbaar via `ac_power_invert_sign`) |
| `33000–33001` | `uint32` | `× 0,01` | `kWh` | Cumulatief totaal geladen energie *(verifieer schaal `0.01` vs `0.1` en AC-vs-DC live met `probe-modbus`!)* |
| `33002–33003` | `uint32` | `× 0,01` | `kWh` | Cumulatief totaal ontladen energie *(verifieer live met `probe-modbus` naast `32102` DC en `32202` AC!)* |
| `35100` | `uint16` | `1` | code | Interne omvormerstatus |

#### Schrijf- en verificatieregisters

| Adres | Waarden | Functie |
| :--- | :--- | :--- |
| `42000` | `21930` (`0x55AA`) = AAN, `21947` (`0x55BB`) = UIT | RS-485 / Externe Force Mode schakelaar |
| `42010` | `0` = Stop, `1` = Force Charge, `2` = Force Discharge | Force Mode opdracht |
| `42011` | `12..100` (`%`) | **Target SoC crash-vangnet** bij `LADEN` (`100` bij balancering) |
| `42020` | `0..max_charge_w` (stappen van `50 W`) | Force Charge doelvermogen |
| `43000` | `0` = Manual, `1` = Zelfconsumptie (Anti-feed), `2` = Trade | Native werkmodus Marstek |
| `44002` | `0..max_charge_w` (stappen van `50 W`) | Max. laadvermogen in *Zelfconsumptie* |
| `44003` | `0..max_discharge_w` (`0` blokkeert ontladen) | Max. ontlaadvermogen in *Zelfconsumptie* |

### 4.2 Exacte schrijfvolgordes per stand

| Stand | Volledige registervolgorde | Gedrag van Marstek × AstraMeter |
| :--- | :--- | :--- |
| **`ONTLADEN`** | 1. `42010 = 0` (Force stop **eerst**)<br>2. `42000 = 0x55BB` (RS-485 uit)<br>3. `43000 = 1` (Zelfconsumptie)<br>4. `44002 = max_charge_w` (`800`)<br>5. `44003 = max_discharge_w` (`800`) | AstraMeter actief: ontlaadt tot `800 W` bij vraag, laadt gratis tot `800 W` bij PV-overschot. |
| **`NEUTRAAL` / `EV-PAUZE`** *(primair: `max_discharge_zero`)* | 1. `42010 = 0` (Force stop **eerst**)<br>2. `42000 = 0x55BB` (RS-485 uit)<br>3. `43000 = 1` (Zelfconsumptie)<br>4. `44002 = max_charge_w` (`800`)<br>5. `44003 = 0` | AstraMeter actief: **ontlaadt niet (`0 W`)**, maar vangt onverwacht PV-overschot nog steeds automatisch op! |
| **`NEUTRAAL` / `EV-PAUZE`** *(fallback: `force_standby`)* | 1. `42000 = 0x55AA`<br>2. `42010 = 0` | Alleen gebruiken als `probe-modbus --test-neutral` toont dat jouw firmware `44003 = 0` negeert. **Let op:** in `force_standby` wordt onverwacht PV-overschot in `NEUTRAAL` **niet** automatisch opgevangen! |
| **`LADEN`** *(default: `enable_rs485_before_force_mode: true`)* | 1. `42020 = charge_w` (50 W-stap)<br>2. `42011 = target_soc` (crash-vangnet)<br>3. `42000 = 0x55AA`<br>4. `42010 = 1` (Force Charge **als laatste!**) | Laadt geforceerd uit het net (en PV gaat mee). Stopt autonoom bij `target_soc` ook als VenusPilot zou crashen. *(Verifieer `42000`/`42010` volgorde live met `probe-modbus --test-charge-order`.)* |

### 4.3 Per-register Write-on-change & Read-back verificatie (*Trust, but Verify*)

```mermaid
sequenceDiagram
    participant Sched as Scheduler (15m / EV)
    participant Drv as MarstekModbusDriver
    participant Bat as Marstek Venus E 3.0 (:502)
    participant Hom as Homey Alert

    Sched->>Drv: apply_mode(ModeCommand)
    alt Geen enkel register wijkt af van last_verified_registers
        Drv-->>Sched: Skip write (per-register write-on-change)
    else DRY_RUN = true (Shadow Mode)
        Drv-->>Sched: Logt [SHADOW MODE] alleen gewijzigde registers + reason (0 writes)
    else Live Modbus write (max 3 pogingen)
        Drv->>Bat: Lock + schrijf alleen gewijzigde registers in vaste volgorde
        Note over Drv: Wacht readback_delay_s (3,0 s)
        Drv->>Bat: Lock + lees 32104, 42000, 42010, 42011, 42020, 43000, 44002, 44003
        Bat-->>Drv: Actuele registerwaarden + SoC
        alt Registers kloppen (incl. 42010==0 bij ONTLADEN/NEUTRAAL, of LADEN target bereikt)
            Drv-->>Sched: Update last_verified_registers uit read-back -> OK
        else Mismatch
            Note over Drv: Wis last_verified_registers -> volgende poging schrijft volledige reeks
            Drv-->>Sched: Na 3 pogingen fout -> Homey alert (30m cooldown)
        end
    end
```

* **Per-register write-on-change, cold-start seeding & drift-detectie (`last_verified_registers`):**
  * De eerste succesvolle `poll()` op koude start vult `last_verified_registers`, zodat `42010 = 0` wordt overgeslagen als `42010` al `0` is (en tussen opeenvolgende Modbus-requests zit `inter_request_delay_ms = 50 ms`).
  * Na elke geslaagde read-back slaat de driver de werkelijk teruggelezen waarden van `42000`, `42010`, `42011`, `42020`, `43000`, `44002` en `44003` op. Een wissel tussen `ONTLADEN ↔ NEUTRAAL` schrijft daardoor **uitsluitend register `44003`**. `apply_mode()` slaat alleen over als alle gewenste registerwaarden in `full_writes` exact matchen met `last_verified_registers` (voorkomt het overslaan van een nieuw identiek `LADEN`-commando nadat de firmware eerder `42010 -> 0` zette).
  * **30s drift-detectie:** Elke `poll()` vergelijkt de 7 controleregisters met het laatst opgelegde commando. Bij een externe wijziging (Bypass-fout, app-wijziging) wist de driver de cache, logt een warning en triggert `scheduler.py` direct een herstel-write. **Uitzondering:** `42010 == 0` tijdens `LADEN` wanneer `SoC >= target_soc - 1%` (of `>= 99%`) wordt als reguliere voltooiing behandeld en níét als drift.
* **Slimme target-SoC read-back:** Zodra de Marstek tijdens `LADEN` de opgegeven `42011 TARGET_SOC` (of `>= 99%`) bereikt, zet de firmware zelf `42010` terug naar `0`. De watchdog herkent dit (`force_mode == 0` terwijl `SoC >= target_soc - 1%` of `>= 99%`) als reguliere voltooiing.

### 4.4 BMS 0%-glitchfilter & 100% LFP-celbalancering
* **BMS-glitchfilter (`SocGlitchFilter`):** Incidentele `0%`-uitlezingen of sprongen groter dan `15%` binnen één 30s-poll worden genegeerd en op de laatst geldige SoC vastgehouden, totdat **3 opeenvolgende polls** binnen **`±2%`** van elkaar liggen (zo reset een normale 1%-verspringing tijdens laden/ontladen de bevestigingsteller niet).
* **Periodieke 100%-celbalancering (`BalanceMonitor`):**
  * **Dag 7–13 (soft trigger):** Als het normale 36-uurs plan niet vanzelf `99,5%` SoC aantikt, voegt de LP een zachte doelbeperking met **slack-variabele $s \ge 0$** (`e_{t*} + s >= E_max - 0,01`, strafkosten `10,0 · s`) toe (op korte horizons met `blocked_grid_charge_slots` op volledige-dag pieken). Hierdoor blijft de LP **altijd oplosbaar** (nooit `INFEASIBLE`), ook op een korte horizon vóór 13:05 CET.
  * **Dag 14+ (hard trigger):** Forceert `LADEN` (`42011 = 100%`), maar **pauzeert automatisch in `NEUTRAAL` tijdens prijspieken** (`price_buy >= P75` én `> daggemiddelde + € 0,005`, altijd berekend over de volledige 96-kwartier kalenderdag). De accu ontlaadt dan niet, behoudt zijn voortgang richting 100%, en hervat `LADEN` zodra de piek zakt.
  * **Aangescherpte afrondvoorwaarde (`BalanceMonitor.observe`):** Zowel de 10-minuten taper-timer (`SoC >= 99%` én `|AC-vermogen| <= 50 W`) als de cumulatieve 120-minuten veiligheidstimeout (`SoC >= 98%`) lopen **uitsluitend** wanneer de accu daadwerkelijk in een laadcontext zit:
    1. in stand `LADEN` (tijdens `balancing_soft` wordt bij `SoC >= 99%` zonder PV-overschot en buiten een piek over **meerdere opeenvolgende kwartieren** `LADEN` vastgehouden totdat de 10-minuten taper afrondt), óf
    2. in `NEUTRAAL` of `ONTLADEN` (Zelfconsumptie) met reëel PV-overschot (`> 100 W`), óf
    3. wanneer de firmware tijdens `LADEN` zelf `42010` naar `0` heeft teruggezet bij `SoC >= 99%`.
    Tijdens een piekpauze in `NEUTRAAL` wordt de cumulatieve 120m-teller **gepauzeerd** (niet gewist zolang `SoC >= 98%`) zodat al opgebouwde balansvoortgang behouden blijft; de 10m-tapertimer reset pas na **2 opeenvolgende polls met `|AC| > 80 W`** zodat schommelende BMS-balansstromen (`40–120 W`) de afronding niet steeds weggooien.

---

## 5. Zelfkalibrerende Gesloten Lus (`storage.py` & `calibration.py`)

VenusPilot draait op **SQLite in WAL-mode** (`journal_mode=WAL`, `synchronous=NORMAL`, `busy_timeout=5000`) met exact **3 tabellen**:
1. **`telemetry_15m`** (retentie 90 dagen): kwartiergemiddelden van P1 (`grid_avg_w` primair uit DSMR kWh-tellerdelta), PV werkelijk & forecast, Marstek AC-vermogen, start-/eind-SoC, cumulatieve kWh-tellers, EV-vlag, prijzen en modus.
2. **`calibration_state`**: actuele kalibratiewaarden (`load_profile_w` JSON met 5 dagdelen, `base_load_w` = `nacht` voor compatibiliteit, `pv_factor`, `measured_rte`), RTE-anker (`rte_anchor_*`), `last_full_balance_at`, `ev_charging`, `ev_charging_since`, `ev_release_at_utc` en `last_plan_json`.
3. **`daily_summary`**: 1 dagelijkse spiegelrij per lokale kalenderdag (`base_load_w` = `nacht`, `savings_eur`, `charged_kwh`, `discharged_kwh`, `pv_pred_kwh`, `pv_actual_kwh`, `pv_error_kwh`, `mode_switches`, `modbus_uptime_pct`, `balanced_full`).

### De 3 zelfkalibrerende parameters

| Parameter | Start | Clamp | Timing & voorwaarden | Exacte berekening |
| :--- | :---: | :---: | :--- | :--- |
| **`load_profile_w`** *(5 dagdelen; `base_load_w` = `nacht`)* | `400/450/450/600/450 W` | Per blok (`[200, 700]` t/m `[200, 1500] W`) | Dagelijks om **`03:15`** (na `03:10` Insights sync) over de laatste **7 afgeronde lokale kalenderdagen**; per blok-dag **≥ 60% geldige kwartieren** (DST-exact) en **≥ 3 geldige dagen** | Reconstrueert per kwartier excl. EV: $P_{\text{house}} = P_{\text{grid}} + P_{\text{pv,actual}} - P_{\text{batt,ac}}$ ($\ge 50\text{ W}$, **niet** afgekapt op `800 W` zodat airco/koken behouden blijven; `batt_ac_avg_w IS NULL` overgeslagen zodra Modbus bestaat, bij koude start $\le 2500\text{ W}$). Berekent per `(dag, blok)` het **rekenkundig daggemiddelde** en neemt daarna per blok de **mediaan (P50)** van de geldige daggemiddelden. Fallback bij `< 3` dagen: gekalibreerde `nacht` (geclampt), anders `block.default_w`. |
| **`pv_factor`** *(strikt fysiek!)* | `0,85` | `[0,50, 1,30]` | Dagelijks om **`03:15`** over gisteren (max. 1×/dag); **min. 1,0 kWh** ruwe forecast én **≥ 80% dekking** van daglichtkwartieren (`pv_raw > 20 W`) met geldige `pv_actual_w` | $\text{ratio} = \text{clip}(\text{kWh}_{\text{pv,actual}} / \text{kWh}_{\text{pv,raw}},\; 0{,}50,\; 1{,}30)$, gevolgd door EWMA ($\alpha = 0{,}10$): $\text{pv\_factor}_{\text{nieuw}} = 0{,}10 \cdot \text{ratio} + 0{,}90 \cdot \text{pv\_factor}_{\text{oud}}$. |
| **`measured_rte`** | `0,80` | `[0,74, 0,86]` | Gecheckt tijdens elke **`30 s` poll**; update/anker-reset alleen bij **rustige accu (`abs(AC) <= 50 W`) én schone SoC (`soc_raw == soc_filtered`)** of direct na 100%-balans; vereist **≥ 7 dagen én ≥ 15,0 kWh** geladen | Uit cumulatieve Marstek-tellers (`33000`/`33002`), SoC-gecompenseerd in AC-ontlaadbare kWh: $\text{RTE}_{\text{window}} = \frac{\Delta E_{\text{dis}} + \Delta E_{\text{soc,ac}}}{\Delta E_{\text{chg}}}$, EWMA ($\alpha = 0{,}05$). |

* **Teller-reset & sanity check op `measured_rte`:** Bij een negatieve tellerdelta ($\Delta E_{\text{chg}} < 0$ of $\Delta E_{\text{dis}} < 0$, bijv. na firmware-reset) — níét bij $\Delta E_{\text{chg}} = 0$ — of wanneer $\text{RTE}_{\text{window}}$ buiten `[0,50; 1,00]` valt, logt VenusPilot een waarschuwing en reset hij het anker **zonder** `measured_rte` aan te passen.
* **Standby-eigenverbruik in stille weken:** Het omvormer-eigenverbruik van `~10–12 W` (`~1,8 kWh/week`) drukt de gemeten RTE in stille weken optisch iets omlaag; dit wordt bewust rustig gedempt door de trage EWMA (`α = 0,05`) en ondergrens `0,74`.

---

## 6. Tijdslijn, Homey-koppeling & Faalmodus-matrix

### 6.1 Dagelijkse ritmiek, API & Homey-koppeling (`scheduler.py`, `homey.py`, `api.py`)
* **Elke 30 s:** P1-bridge poll (incl. kWh-tellers + rollover-overdracht), Modbus-poll (`32100–44003`, `50 ms` pauze tussen requests, drift-detectie + direct herstel), BMS-filter, `BalanceMonitor`-check, `measured_rte`-ankercheck (alleen bij `|AC| <= 50 W` + schone SoC of post-balans), EV-safetycheck (persistente `ev_release_at_utc` + 12u timeout + optionele 10-min EV-polling fallback), optionele Homey live PV-poll en kwartier-aggregatie.
* **Elke 60 s (+ direct bij moduswissel):** Push van de 7 velden (`SoC`, `Vermogen`, `Modus`, `Base load` = `nacht`-dagdeel, `PV-factor`, `RTE`, `Besparing vandaag`) naar het Homey Advanced Virtual Device via `PUT /api/manager/devices/device/<id>/capability/<cap>` met `Authorization: Bearer <HOMEY_API_KEY>`. Verifieer vooraf read-only met `python -m venuspilot.cli probe-homey`. Het volledige 5-dagdelenprofiel `load_profile_w` is zichtbaar via `GET /api/status`, en het per-slot verwachte verbruik (`base_load_w`) via `GET /api/schedule`.
  * **Alerts (Homey Pro 2023+ / Self-Hosted):** Stuurt `GET <HOMEY_BASE_URL>/webhook?event=<alert_webhook_event>&tag=<bericht>` (configureerbaar via `homey_webhook_path`; legacy Homey Pro 2016–2019: `/api/manager/logic/webhook/{event}`).
  * **Tekenconventie voor Homey Energy:** Intern gebruikt VenusPilot `+ laden / - ontladen`. Met `homey_power_invert_sign: true` in `config.yaml` wordt uitsluitend het gepushte AVD-vermogen omgekeerd (`+ ontladen / - laden`) zonder interne logs of SQLite aan te passen.
* **Elk kwartier (`:00/:15/:30/:45 + 3s`):** EPEX/Open-Meteo cache-check (met extra retry na `13:05 CET` tot morgen binnen is), LP-herplanning (offloaded via `asyncio.to_thread` zodat de event loop nooit blokkeert), per-register Modbus write-on-change + read-back verificatie.
* **Inkomende endpoints (`POST /api/ev` & `POST /api/override`):** Beide muterende endpoints worden beschermd door `WEBHOOK_SECRET` (header `X-API-Key: <secret>` of `?token=<secret>`). Bij een lege `WEBHOOK_SECRET` logt Shadow Mode (`DRY_RUN=true`) een luide `WARNING`; in live mode (`DRY_RUN=false`) zijn beide endpoints **fail-closed (`HTTP 503`)** tot een secret is ingesteld.
  * `POST /api/ev`: `charging: true` schakelt **direct (`< 1 s`)** naar `EV-PAUZE` en slaat `ev_charging_since` persistent op in SQLite; `charging: false` persisteert `ev_release_at_utc` in SQLite en laat na **`45 s`** debounce los (overleeft dus ook een container-herstart tijdens de 45 s!).
  * **Beveiliging tegen vastlopende `EV-PAUZE`:** Als een stop-webhook gemist wordt (bijv. tijdens een Homey-herstart), controleert de optionele Homey EV-polling fallback (`ev_device_id` + `ev_power_capability`, drempel `500 W`, elke 10 min) of de laadpaal nog laadt; daarnaast geeft de persistente **`ev_max_pause_hours: 12`** timeout `EV-PAUZE` sowieso vrij (ook na een container-herstart) met een Homey-alert.
  * `POST /api/override`: tijdelijke handmatige stand (`AUTO`, `LADEN`, `NEUTRAAL`, `ONTLADEN`), volledig geserialiseerd onder `_plan_lock`. Een handmatige override wint bewust van `EV-PAUZE`, maar logt daarbij een `WARNING` en meldt `"ev_charging_active": true` in de API-response.
* **24/7 Liveness (`/health` & crash-supervisor):** Elke achtergrondtaak (ook in `p1-bridge`) draait met een volledige `try/except`-loop én een `done_callback` die bij een fatale crash `CRITICAL` logt en `SIGTERM` naar het eigen proces stuurt voor een schone Docker-herstart. `GET /health` controleert of alle taken leven én of `last_poll_at < 120 s` en `last_plan_at < 25 min` zijn (met `120 s` startup-graceperiod) en geeft anders **HTTP `503`** terug aan de Docker `healthcheck`.
* **Homey Dashboard widget (`/schedule`):** Kale HTML/SVG-pagina zonder externe CDN's. **Let op:** deze iframe laadt uitsluitend lokaal op je LAN (of via Tailscale/VPN); als je Homey Dashboard via `https://` opent, kunnen sommige browsers een `http://`-iframe blokkeren (*mixed content* — gebruik dan lokaal `http` of een interne reverse proxy met TLS).
* **`03:10` lokaal:** 7-dagen Homey Insights sync (via `asyncio.to_thread` + thread-safe `Storage` `RLock`).
* **`03:15` lokaal:** Kalibratie 5-dagdelen `load_profile_w` (mediaan van 7 daggemiddelden) + `pv_factor` (over gisteren), wegschrijven `daily_summary` spiegelrij en opschonen van `telemetry_15m` ouder dan 90 dagen (via `asyncio.to_thread`).

### 6.2 Faalmodus-matrix

| Storing | Direct gedrag van het systeem | Melding & herstel |
| :--- | :--- | :--- |
| **VenusPilot container crasht tijdens `LADEN`** | Marstek laadt door tot maximaal `42011 TARGET_SOC` (blok-eind SoC) en stopt dan zelf (`42010 -> 0`). | Docker herstart `venuspilot` automatisch (`restart: unless-stopped`); `p1-bridge` + `astrameter` draaien ononderbroken door. |
| **Homey Energy Dongle offline / Wi-Fi weg** | `p1-bridge` geeft na `15 s` HTTP `503` *(verwacht: AstraMeter stopt met regelen; verifieer live of gebruik `P1_STALE_HTTP_MODE=zero` voor `0 W`)* en herverbindt met backoff (`1–30 s`). | Na `60 s` stuurt VenusPilot een Homey-alert + herstelmelding zodra DSMR terug is. |
| **Marstek Modbus TCP (:502) onbereikbaar** | Socket wordt gesloten, `last_verified_registers` wordt gewist en elke 30 s opnieuw verbonden; AstraMeter blijft via UDP werken zolang de accu zelf op het LAN hangt. | Na `180 s` (`outage_alert_after_s`) stuurt VenusPilot één Homey-alert (+ recovery-melding bij herstel). |
| **EnergyZero API tijdelijk onbereikbaar (< 36 u)** | Eerst fallback naar legacy-endpoint (4×15m expansie); faalt ook die, dan draait de laatst gecachte 36-uurs prijzentabel door. | Elk uur (en elk kwartier na 13:05 CET) wordt opnieuw opgehaald. |
| **EnergyZero-cache volledig leeg (> 36 u uitval)** | Harde fallback: schakelt veilig terug naar **`ONTLADEN`** (normale zelfconsumptie) zonder crash of exception. | Logt duidelijke warning en stuurt één Homey-alert (`epex_cache_empty`, 30m cooldown). |
| **Homey Pro herstart of onbereikbaar** | `p1-bridge`, `astrameter` en `venuspilot` draaien zelfstandig door op Proxmox. **Let op:** tijdens de herstart komen `POST /api/ev`-webhooks niet aan. | Gemiste EV-stop wordt opgevangen door de optionele EV-polling fallback (zodra Homey terug is) en de 12u `EV-PAUZE`-timeout. |
| **BMS meldt kortstondig `0%` SoC** | `SocGlitchFilter` houdt de laatst geldige SoC vast totdat 3 opeenvolgende polls binnen `±2%` bevestigen. | Geen foutieve `LADEN`-trigger of foutief RTE-anker. |
