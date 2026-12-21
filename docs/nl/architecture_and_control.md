# VenusPilot: technische documentatie

> **Taal / Language:** [English](../architecture_and_control.md) · **Nederlands** · [Overzicht (NL)](README.md) · [Installatie & Configuratie (NL)](installation_and_configuration.md)

VenusPilot is een lokale regelaar voor de Marstek Venus E 3.0 thuisbatterij. Het uitgangspunt is simpel: de batterij vullen met eigen zonnestroom of goedkope netstroom, en die energie pas gebruiken wanneer stroom het duurst is. Voor een paar cent verschil blijft de accu stil staan, zodat hij niet onnodig slijt.

> [!NOTE]
> **Focus op Nederland:** VenusPilot is specifiek ontwikkeld voor **Nederland** (Nederlandse 2027-tarieven zonder saldering, Nederlandse EPEX SPOT via EnergyZero, DSMR P1-slimme meters en vaste netbeheerkosten zonder piek-/capaciteitstarief). In andere landen — met afwijkende energiebelasting, btw, terugleverregels, capaciteitstarieven (zoals in België), vaste EEG-vergoedingen (Duitsland) of andere biedzones — **kunnen kosten, opbrengsten en de optimale sturing wezenlijk afwijken**.

## In het kort

De aansturing werkt op twee snelheden. Elke seconde wordt het netto verbruik van de slimme meter uitgelezen, zodat de batterij binnen ongeveer een seconde kan bijregelen als je een apparaat aanzet of als er een wolk voor de zon trekt. Elk kwartier kijkt de planner tot 36 uur vooruit met echte kwartierprijzen (inclusief die van morgen zodra ze rond 13:05 bekend zijn) en een lokale zonvoorspelling.

Achter de planning zit geen zwarte doos of AI, maar een vaste wiskundige berekening. Die rekent met de echte kosten: het omzettingsverlies van de batterij, een vast bedrag voor slijtage (`€ 0,02/kWh`), een kleine extra marge op netladen en terugleverhandel (`€ 0,01/kWh`) en aparte prijzen voor inkopen en terugleveren (ook bij negatieve prijzen). De batterij laadt alleen uit het net of levert terug aan het net als het prijsverschil die kosten goedmaakt, en kiest per kwartier een van vijf standen: `CHARGE` (netladen), `DISCHARGE` (zelfconsumptie/ontladen), `EXPORT` (actief terugleveren via Force Discharge op zeldzame lucratieve pieken), `HOLD` (vasthouden, maar onverwachte zon wel opvangen) of `EV_PAUSE` (niet ontladen terwijl de auto laadt). Kleine prijsschommelingen worden genegeerd om onrustig schakelen te voorkomen.

Op basis van de afgelopen week (exponentieel recentheidsgewogen met een halveringstijd van 5 dagen) leert VenusPilot gewogen `P25`/`P50`/`P75`-verbruikskwantielen in vijf dagdelen (`night`, `morning`, `afternoon`, `evening_peak` en `late_evening`), waarbij de Tukey trimean (`0,25·P25 + 0,50·P50 + 0,25·P75`) de centrale LP-last stuurt en `P75` de PV-unmasking beschermt. Een losse wasdag of avondje uit eten (≤ 21% gewicht) kaapt het profiel niet, maar draait tijdens een hittegolf elke middag de airco, dan schuift de planning binnen 2–3 dagen mee. Op eenzelfde manier houdt hij bij hoeveel je panelen echt opwekken vergeleken met het weerbericht, en hoe efficiënt de batterij in de praktijk is.

Alles draait op je eigen netwerk. Bij het laden uit het net geeft VenusPilot altijd een maximaal stoppercentage (`42011 TARGET_SOC`) rechtstreeks door aan de batterij, zodat hij ook bij een servercrash zelf stopt. Na elke schakeling wordt gecontroleerd of de batterij echt heeft geluisterd, en elke een à twee weken laadt hij een keer vol tot 100% om de cellen in balans te houden.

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
| Operationeel (snel) | `p1-bridge` + `astrameter` | `1 Hz` / `~0,6–1,0 s` | WebSocket → HTTP JSON → UDP | Vertaalt het gesaldeerde P1-netvermogen naar een virtuele CT002-meter. De Marstek regelt in zijn eigen *Self-Consumption*-stand zelf op 0 W. |
| Planning en bewaking | `venuspilot` | `30 s` poll / `15 min` plan | Modbus TCP (`:502`) | Bepaalt per kwartier of de Marstek mag ontladen (`DISCHARGE`), mag terugleveren (`EXPORT`), moet vasthouden (`HOLD`), op EV-pauze staat (`EV_PAUSE`) of moet netladen (`CHARGE`), en bewaakt de accu met read-back en watchdogs. Het kwartiergemiddelde `grid_avg_w` komt primair uit de cumulatieve DSMR kWh-tellerdelta (met 30s-samples als fallback). |
| Presentatie en events | `Homey` | `60 s` + event-driven | Homey Local REST API | Toont 7 kerngetallen en Insights, stuurt pushmeldingen en geeft direct door wanneer de EV-laadpaal start of stopt. |

- **Procesisolatie en gedeelde image:** `p1-bridge` bouwt de gedeelde `venuspilot:local` Docker-image (`docker compose build p1-bridge`) en draait in een eigen container (`command: ["python", "-m", "venuspilot.p1_bridge"]`). `venuspilot` hergebruikt exact diezelfde image zodat SciPy maar één keer gebouwd wordt en een herstart of update van `venuspilot` de 1-seconde-lus van AstraMeter nooit raakt.
- **Netwerk, Docker en container-hardening:** `astrameter` draait op `network_mode: host` (nodig voor Marstek UDP-broadcast discovery) met `command: ["astrameter", "-c", "/config/config.ini"]` en `DASHBOARD_ALLOW_WRITE = False`. `p1-bridge` bindt intern op `0.0.0.0:8081`, publiceert op de host alleen `127.0.0.1:8081:8081` voor `astrameter`, en is voor `venuspilot` bereikbaar via `http://p1-bridge:8081/api/p1`. Alle drie de services gebruiken Docker log-rotatie (`max-size: 10m`, `max-file: 5`). `p1-bridge` en `venuspilot` hebben een Docker `healthcheck` op `/health` (plus een interne watchdog op `SIGTERM`). De `Dockerfile` installeert OS-`tzdata` (zodat `TZ=Europe/Amsterdam` zowel in `ZoneInfo` als in C-level log-timestamps werkt), installeert alle transitieve pakketten uit `requirements.lock` met hash-controle (`pip install --require-hashes --no-deps`), en draait als non-root gebruiker `venuspilot` met schrijfrechten beperkt tot `/data` en `/app/config` (`/app/src` blijft alleen-lezen).

---

## 2. Laag 1: de 1-seconde-lus (`p1_bridge.py` en AstraMeter)

De Homey Energy Dongle (met Local API ingeschakeld) opent een lokale WebSocket (`ws://<dongle-ip>/ws`) die continu rauwe DSMR-telegrammen streamt.

### 2.1 Telegrammen opbouwen en CRC16-IBM controleren

WebSocket-pakketten kunnen op willekeurige plekken zijn opgeknipt. `DsmrStreamBuffer` in [p1_bridge.py](../../src/venuspilot/p1_bridge.py) verwerkt ze in vijf stappen:

1. Binnenkomende chunks worden direct als `bytearray` gebufferd (zonder vroegtijdige `decode(..., errors="ignore")`), met `max_size = 65536` op `websockets.connect`.
2. Alle volledige telegrammen worden uitgesneden vanaf `b"/"` tot en met `b"!"` plus 4 hex-bytes.
3. **Corrupte, gefragmenteerde checksums:** staan er ná `b"!"` minstens 4 bytes die géén geldige hex zijn (bijvoorbeeld `b"!A1BG"` zonder `\r\n`), dan snijdt de buffer het frame nooit af op `bang + 1`, maar op de eerstvolgende `\n` of op `bang + 5`. Daardoor gaan de corrupte bytes altijd mee naar `verify_dsmr_crc()` en worden ze netjes afgekeurd.
4. Pas na het uitsnijden van geldige frames wordt de buffer begrensd op `32 KiB`: hoogstens een begrensd stuk vanaf een latere `b"/"` met index `> 0` blijft staan, en ruis zonder `b"!"` wordt helemaal geleegd om geheugenlekken (OOM) te voorkomen.
5. Elk frame met een non-ASCII byte (`>= 0x80`) wordt al vóór de CRC16-check afgekeurd, zodat bit-flips niet stilletjes verdwijnen. Daarna controleert `verify_dsmr_crc()` de 4-teken hex-checksum met CRC16-IBM (`poly = 0xA001`, init `0x0000`) over de rauwe bytes van `b"/"` t/m `b"!"`. Lege checksums (DSMR 2.2) worden standaard geweigerd (`allow_empty_crc=False`, strikt opt-in). Pas na een geslaagde checksum wordt als ASCII gedecodeerd; foute frames verhogen `crc_errors` of `non_ascii_errors`.

### 2.2 Gesaldeerd netto totaalvermogen en kWh-tellers

Slimme 3-fasenmeters geven zowel losse fasevermogens (`21.7.0`, `41.7.0`, `61.7.0`) als het al door de meter gesaldeerde totaalvermogen door. `parse_dsmr_telegram()` gebruikt uitsluitend de totaalregisters:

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
| EPEX-kwartierprijzen | `https://public.api.energyzero.nl/public/v1/prices` (`energyType=ENERGY_TYPE_ELECTRICITY`, `interval=INTERVAL_QUARTER`) | 96 kwartieren/dag (kale EPEX `base`) | Controleert elk item met `math.isfinite()` (losse `null`/`NaN`/`Inf`-waarden worden overgeslagen in plaats van de hele response weg te gooien). Bewaart alle 96 kwartieren van vandaag (`include_past_today=True`), cachet de volledige prijsreeks bij elke verse fetch in SQLite (`cached_price_slots_json`) en slaat de laatste volledige dag op als fallback voor `v_end`. Bij opstarten filtert `_restore_forecast_caches()` vanaf lokaal `00:00` en splitst op `current_q`: verleden slots gaan door `_dedup_finite_reference_slots()` en actieve slots (`>= current_q`) door `_normalize_contiguous_slots(..., max_quarters=200)`, zodat een oud ochtendgat nooit de avond- of morgenprijzen afkapt. Logt het aantal kwartieren per lokale dag en waarschuwt bij een afwijking van `96` (`92`/`100` bij zomer-/wintertijd). Bij uitval valt de code terug op het legacy-endpoint (4×15m expansie). |
| Open-Meteo PV | `https://api.open-meteo.com/v1/forecast` (`minutely_15=global_tilted_irradiance`, `timezone=UTC`, `forecast_days=3`) | 15 min in UTC (`-15 min` uitgelijnd) | Open-Meteo `global_tilted_irradiance` is het gemiddelde over het voorafgaande kwartier (`12:00Z` = `11:45Z–12:00Z`), terwijl EPEX-slots op de start van het kwartier staan (`11:45Z`). `_align_open_meteo_quarter_start()` verschuift elke timestamp daarom `-15 min`, zet `null`/`NaN`/`Inf` om naar `0.0` en cachet verse fetches in SQLite (`cached_pv_forecast_json`). Ruwe voorspelling: $`P_{\text{pv,raw}}(t) = \sum_s \text{GTI}_s(t) \cdot \text{kWp}_s`$. Azimuth bij Open-Meteo: `0 = Zuid`, `-90 = Oost`, `+90 = West`. |
| Homey Insights & live polls | `GET /api/manager/insights/log/<quote(uri)>/<quote(id)>/entry?resolution=last7Days` en `GET /api/manager/devices/device/<quote(dev_id)>` | 1 uur (7d) of live poll | Draait één keer per dag om `03:10` (plus bij koude start). Alle device-ID's, capability-ID's en Insights-URI's in `fetcher.py`, `homey.py` en `cli.py` worden percent-encoded met `urllib.parse.quote(..., safe="")`. Ondersteunt ISO-8601 strings en integer epoch-milliseconden, waarschuwt als `unit` afwijkt van `"W"`, controleert live PV/EV-waarden met `math.isfinite()`, en vult aan via `INSERT OR IGNORE` en `UPDATE ... WHERE IS NULL`. |

### 3.2 Zonneplan 2027-tariefformule (zonder saldering)

Omdat saldering per 2027 vervalt, rekent VenusPilot met aparte inkoop- en terugleverprijzen. Alle constanten zijn aan te passen in `config.yaml`:

```math
p_{\text{buy}}(t) = (1 + \text{BTW}) \cdot p_{\text{spot}}(t) + c_{\text{inkoop}} + c_{\text{EB}} = 1{,}21 \cdot p_{\text{spot}}(t) + 0{,}1265
```

```math
p_{\text{sell}}(t) = p_{\text{spot}}(t) + c_{\text{bonus}} = p_{\text{spot}}(t) + 0{,}0200
```

- `0,0200` (inkoopvergoeding) en `0,1065` (energiebelasting) zijn al inclusief btw. De factor `1,21` gaat dus alleen over de kale EPEX-prijs. *(Controleer begin januari 2027 de definitieve energiebelasting en inkoopvergoeding van je Nederlandse leverancier in `config.yaml`.)*
- Op $`p_{\text{sell}}`$ zit geen `max(0, ...)`-clamp. Zakt de kale EPEX-prijs onder `-€ 0,02/kWh` (bijvoorbeeld `-€ 0,10/kWh`, dus $`p_{\text{sell}} = -€\ 0{,}08/\text{kWh}`$), dan ziet de planner dat terugleveren geld kost en geeft hij voorrang aan het opslaan van zonoverschot.
- **Nederlandse tariefstructuur:** Deze kWh-formule gaat uit van afschaffing van saldering en geen vermogens-/capaciteitstarief. In landen met andere belastingstructuren, tijdafhankelijke nettarieven, capaciteitstarieven of een andere EPEX-biedzone moeten `config.yaml` en mogelijk de LP-doelfunctie of prijsbron worden aangepast.

### 3.3 Accucapaciteitsmodel (geen dubbele DoD)

In [config.py](../../src/venuspilot/config.py) wordt onderscheid gemaakt tussen twee waarden:

- `nominal_capacity_kwh = 5.12`: celcapaciteit volgens de datasheet.
- `usable_capacity_kwh = 4.70`: werkelijk AC-ontlaadbare energie bij `800 W` over het bruikbare SoC-bereik (`min_soc_pct = 12%` t/m `max_soc_pct = 100%`).

De accustatus $`e_t`$ in het Linear Program wordt direct in AC-ontlaadbare kWh uitgedrukt ($`e_t \in [0;\; 4{,}70]`$):

```math
e_{\text{usable}}(\text{SoC}) = \text{clip}\!\left(\frac{\text{SoC} - 12}{100 - 12},\; 0,\; 1\right) \cdot 4{,}70
```

```math
e_{t+1} = e_t + \text{RTE} \cdot (c_{\text{grid}, t} + c_{\text{pv}, t}) - (d_{\text{house}, t} + d_{\text{export}, t})
```

Omdat laden direct met `measured_rte` wordt vermenigvuldigd en totaal ontladen $`d_{\text{house}, t} + d_{\text{export}, t}`$ 1-op-1 van `0..4,70 kWh` afgaat, drukken DoD (88%) en $`\sqrt{\text{RTE}}`$ de bruikbare capaciteit nooit dubbel omlaag.

### 3.4 LP-formulering (`planner.py`, SciPy HiGHS)

Elk kwartier op `:00/:15/:30/:45 + 3s` (en direct bij een EV-event) bouwt `build_plan()` een sparse Linear Program over alle beschikbare kwartieren $`t \in \{0, \dots, N-1\}`$ ($`N \le 144`$, maximaal 36 uur). De oplostijd is ongeveer 2 tot 5 ms.

**Voorspelde stromen per kwartier ($`\Delta t = 0{,}25\text{ u}`$):**
- Huisvraag per dagdeel (lokale tijd `Europe/Amsterdam`): $`L_t = \text{load\_profile\_w}[\text{dagdeel}(t)] \cdot 0{,}25 / 1000`$, waarbij `load_profile_w` de recentheidsgewogen Tukey trimean (`0,25·P25 + 0,50·P50 + 0,25·P75`) is van de vijf instelbare dagdelen (`night` 00–07, `morning` 07–12, `afternoon` 12–17, `evening_peak` 17–21, `late_evening` 21–24), met fallback op `base_load_w`. Pass 2 PV-unmasking gebruikt daarnaast het gekalibreerde `P75`-kwantiel (`load_profile_quantiles`) van elk dagdeel.
- PV-opwek: $`S_t = (P_{\text{pv,raw}}(t) \cdot \text{pv\_factor}) \cdot 0{,}25 / 1000`$
- Netto huisvraag: $`\text{net\_load}_t = \max(0,\; L_t - S_t)`$
- PV-overschot: $`\text{pv\_surplus}_t = \max(0,\; S_t - L_t)`$

**Vijf beslisvariabelen per kwartier $`t`$ (plus optionele slack $`s \ge 0`$ bij `balancing_soft`):**
1. $`c_{\text{grid}, t} \in [0,\; P_{\text{chg,max}} \cdot 0{,}25]`$: AC-energie geladen uit het net (kWh).
2. $`c_{\text{pv}, t} \in [0,\; \min(P_{\text{chg,max}} \cdot 0{,}25,\; \text{pv\_surplus}_t)]`$: AC-energie geladen uit eigen zonoverschot (kWh).
3. $`d_{\text{house}, t} \in [0,\; \min(P_{\text{dis,max}} \cdot 0{,}25,\; \text{net\_load}_t)]`$: AC-energie ontladen voor huisverbruik, gewaardeerd tegen $`p_{\text{buy}, t}`$ (kWh).
4. $`d_{\text{export}, t} \in [0,\; P_{\text{dis,max}} \cdot 0{,}25]`$ (of `0` bij `allow_grid_export_arbitrage = false`): AC-energie actief teruggeleverd aan het net via Force Discharge, gewaardeerd tegen $`p_{\text{sell}, t}`$ (kWh).
5. $`e_{t+1} \in [0,\; E_{\text{usable}}]`$: AC-ontlaadbare accu-inhoud aan het eind van kwartier $`t`$ (kWh).

**Beperkingen:**
- Energiebalans: $`e_{t+1} - e_t - \text{RTE}\cdot c_{\text{grid}, t} - \text{RTE}\cdot c_{\text{pv}, t} + d_{\text{house}, t} + d_{\text{export}, t} = 0`$, met $`e_0 = e_{\text{usable}}(\text{SoC}_{\text{nu}})`$.
- Laadvermogenslimiet: $`c_{\text{grid}, t} + c_{\text{pv}, t} \le P_{\text{chg,max}} \cdot 0{,}25`$.
- Ontlaadvermogenslimiet: $`d_{\text{house}, t} + d_{\text{export}, t} \le P_{\text{dis,max}} \cdot 0{,}25`$.
- Beveiliging tegen tegelijk laden en ontladen (`d_house = 0` / `d_export = 0`): bij extreem negatieve inkoopprijzen (binnen de EPEX-vloer van `-€ 0,50/kWh`) kan gelijktijdig $`1/\text{RTE}`$ laden en $`1`$ ontladen wiskundig winstgevend worden zodra:

  ```math
  \text{RTE} < 1 \quad \text{én} \quad \frac{p_{\text{buy}, t} + m_{\text{arb}} + \varepsilon}{\text{RTE}} + (c_{\text{deg}} - p_{\text{buy}, t} + \varepsilon) \le 0
  ```

  Met de standaardwaarden (`c_deg = 0,02`, `m_arb = 0,01`, `RTE = 0,80`) gebeurt dat bij $`p_{\text{buy}, t} \le -€\ 0{,}139/\text{kWh}`$ (met een analoge check voor $`d_{\text{export}, t}`$ t.o.v. $`p_{\text{sell}, t}`$). Voor zulke kwartieren zet de LP de ontlaadbovengrens op `0`, zodat $`c_{\text{grid}}`$ zuiver laadt en $`e_{t+1}`$ en `42011 TARGET_SOC` kloppen.

**Doelfunctie (energiekosten plus slijtage minimaliseren):**
Door $`g_{\text{imp}, t} = \text{net\_load}_t - d_{\text{house}, t} + c_{\text{grid}, t}`$ en $`g_{\text{exp}, t} = \text{pv\_surplus}_t - c_{\text{pv}, t} + d_{\text{export}, t}`$ te substitueren en constante termen weg te laten, ontstaat een altijd-begrensd LP, ook bij `-€ 0,50/kWh`:

```math
\min \sum_{t=0}^{N-1} \Big( (p_{\text{buy}, t} + m_{\text{arb}} + \varepsilon)\, c_{\text{grid}, t} + (p_{\text{sell}, t} + \varepsilon)\, c_{\text{pv}, t} + (c_{\text{deg}} - p_{\text{buy}, t} + \varepsilon)\, d_{\text{house}, t} + (c_{\text{deg}} + m_{\text{arb}} - p_{\text{sell}, t} + \varepsilon)\, d_{\text{export}, t} \Big) - v_{\text{end}} \cdot e_N + 10{,}0 \cdot s
```

Met de standaardparameters:
- $`c_{\text{deg}} = €\ 0{,}02/\text{kWh}`$: afschrijving van de batterij, alleen over ontladen kWh ($`d_{\text{house}, t} + d_{\text{export}, t}`$). Gekozen omdat een LFP-accu op ~200–300 cycli/jaar eerder op kalenderleeftijd dan op cyclusslijtage veroudert.
- $`m_{\text{arb}} = €\ 0{,}01/\text{kWh}`$ (`min_arbitrage_margin_eur`): extra marge op netladen (`c_grid`, AC-in) en actieve terugleverhandel (`d_export`, AC-out). Bij `RTE = 0,80` vormt dit op netladen een totale buffer van `€ 0,02 + € 0,01 / 0,80 = € 0,0325/kWh` boven pure RTE-compensatie (vangt ±2% RTE-meetfout op), en `€ 0,03/kWh` op `EXPORT`. Op gratis PV-opslag (`c_pv` → `d_house`) geldt alleen $`c_{\text{deg}} = €\ 0{,}02/\text{kWh}`$.
- $`\varepsilon = €\ 0{,}001/\text{kWh}`$ (`tie_breaker`): voorkomt willekeurige stromen bij exact gelijke prijzen.
- $`v_{\text{end}}`$: conservatieve restwaarde over de laatste volledige kalenderdag ($`\ge 92`$ kwartieren) in de horizon. Heeft geen enkele dag in de horizon minstens 92 kwartieren, dan valt VenusPilot eerst terug op de laatst gecachte volledige dag uit SQLite (`last_full_day_buy_prices`), en pas daarna op de beschikbare kwartieren (met een `WARNING`):

  ```math
  p_{\text{floor}} = c_{\text{inkoop}} + c_{\text{EB}} = 0{,}1265 \quad (p_{\text{spot}} = 0)
  ```

  ```math
  v_{\text{end}} = \max\!\left(0,\; \min\!\left(\max(\bar{p}_{\text{buy,laatste dag}},\; p_{\text{floor}}) - c_{\text{deg}},\; \frac{\max(P_{10,\text{laatste dag}},\; p_{\text{floor}}) + m_{\text{arb}}}{\text{RTE}}\right)\right)
  ```

  Door `max(avg_last_day, p_floor)` blijft $`v_{\text{end}}`$ ook op negatieve stormdagen positief (`€ 0,1065/kWh`), terwijl de bovengrens voorkomt dat de accu aan het eind van de horizon uit het net laadt op gewone prijzen zonder bewezen piek erna.
- Continuïteit, invoervalidatie en foutfallback: `build_plan()` valideert eindigheid op SoC, `measured_rte` ($`[0{,}5;\; 1{,}0]`$), `pv_factor` en verbruiksprofiel. `_normalize_contiguous_slots()` rondt timestamps binnen `±5 s` af naar exacte kwartiergrenzen (scheve timestamps worden met waarschuwing gedropt), verwijdert dubbele timestamps en niet-eindige prijzen, vult een gat van `1–2` kwartieren op via forward-fill (zonder laadblokken over het gat te plakken) en kapt de horizon af vóór een gat van `>= 3` kwartieren. Faalt `linprog` toch, dan schakelt `scheduler.py` terug naar `DISCHARGE` met een melding via Homey.

**Break-even bij `RTE = 0.80` (`c_deg = 0,02`, `m_arb = 0,01`):**
- Netladen voor eigenverbruik loont zodra de latere piekprijs hoger is dan:

  ```math
  p_{\text{piek}} > \frac{p_{\text{buy}} + 0{,}01}{0{,}80} + 0{,}02 \quad (\text{bijv. laden op } €\,0{,}20 \implies \text{piek} > €\,0{,}283)
  ```

- PV-opslag voor eigenverbruik loont zodra de latere inkoopprijs hoger is dan:

  ```math
  p_{\text{piek}} > \frac{p_{\text{sell}}}{0{,}80} + 0{,}02 \quad (\text{bijv. teruglevering } €\,0{,}10 \implies \text{piek} > €\,0{,}145)
  ```

- Actieve terugleverhandel (`EXPORT`, `d_export`) schakelt pas in nadat waardevoller eigenverbruik is gedekt, zodra de terugleverprijs hoger is dan laad-/alternatieve kosten plus slijtage en marge:

  ```math
  p_{\text{sell,piek}} > \frac{p_{\text{buy,laag}} + 0{,}01}{0{,}80} + 0{,}03 \quad \text{(uit net)} \qquad \text{of} \qquad p_{\text{sell,piek}} > \frac{p_{\text{sell,laag}}}{0{,}80} + 0{,}03 \quad \text{(uit PV-overschot)}
  ```

### 3.5 Horizon vóór en ná ~13:05 CET

- **Vóór ~13:05 CET (`tomorrow_available = False`):** de prijzen van morgen zijn nog niet bekend. VenusPilot kopieert vandaag nooit als schatting, maar plant over de resterende kwartieren van vandaag. Zowel $`v_{\text{end}}`$ als de piekdetectie blijven daarbij gebaseerd op alle 96 kwartieren van vandaag, zodat de drempels niet gedurende de dag verschuiven.
- **Vanaf ~13:05 CET (`tomorrow_available = True`):** zodra EnergyZero de 96 kwartierprijzen van morgen publiceert, springt de horizon van ~44 naar ~140 kwartieren. In [scheduler.py](../../src/venuspilot/scheduler.py) wordt bij die overgang één compacte `HORIZON-JUMP SNAPSHOT` gelogd met de stand vlak ervoor (`BEFORE`) en direct erna (`AFTER`), inclusief `v_end`, aantallen blokken en de eerste 8 standen met reden.

### 3.6 Van LP-oplossing naar 5 standen (multi-pass beslislogica)

De continue LP-uitvoer ($`c_{\text{grid}, t}`$, $`c_{\text{pv}, t}`$, $`d_{\text{house}, t}`$, $`d_{\text{export}, t}`$, $`e_{t+1}`$) wordt in vier opeenvolgende stappen omgezet naar concrete standen en Modbus-parameters:

1. **Pass 1 — Basisclassificatie (`mode_threshold_kwh = 0,025 kWh` = `100 W` gem. over 15 min) en balancering:**
   - **Soft-balance (`balancing_soft`, dag 7–13):** als de horizon te kort is om 100% te halen, worden volledige-dag prijspieken toegevoegd aan `blocked_grid_charge_slots`. Zodra `SoC >= 99%` tijdens `balancing_soft` (zonder PV-overschot `> 100 W` en buiten een piek), houdt Pass 1 `CHARGE` over opeenvolgende kwartieren vast totdat `BalanceMonitor` de 10-minuten CV-taper afrondt.
   - **Hard-balance (`balancing_hard`, dag 14+):** op $`t = 0`$ kiest Pass 1 `HOLD` wanneer $`t`$ een prijspiek is of `max_charge_w == 0`, en anders `CHARGE` op `max_charge_w`. Faalt de ingeperkte hard-balance LP met een solverfout (`hard_balance_lp_failed`), dan forceert Pass 1 tot en met het beoogde eindkwartier (`hard_balance_end_idx`) direct `HOLD` op pieken (of bij `max_charge_w == 0`) en `CHARGE` op overige kwartieren, zodat de accu nooit terugvalt op `DISCHARGE` uit de basis-LP.
   - **Normale classificatie:**
     - $`c_{\text{grid}, t} \ge 0{,}025\text{ kWh}`$ → **`CHARGE`** (doelvermogen afgerond op stappen van `50 W`, nooit hoger dan `max_charge_w`).
     - $`d_{\text{export}, t} \ge 0{,}025\text{ kWh}`$ → **`EXPORT`** (doelontlaadvermogen `(d_house + d_export) * 4000 W` afgerond op stappen van `50 W`, nooit hoger dan `max_discharge_w`).
     - $`d_{\text{house}, t} + d_{\text{export}, t} \ge 0{,}025\text{ kWh}`$ → **`DISCHARGE`**.
     - Anders → **`HOLD`**.
   - **EV-bescherming (`ev_block_grid_charging`):** bij `ev_charging == True` op $`t = 0`$ wordt elke niet-`CHARGE`-stand (inclusief `DISCHARGE` en `EXPORT`) omgezet naar **`EV_PAUSE`** (`"EV charging — discharging paused"`). Met de standaard `ev_block_grid_charging: false` mag de accu op goedkope EV-nachten wel meeladen (`CHARGE`). Op een 1-fase aansluiting of gedeelde groep zonder dynamische load-balancing zet je `ev_block_grid_charging: true`; dan wordt ook een `CHARGE`-slot op $`t = 0`$ geblokkeerd naar **`EV_PAUSE`** (`"EV charging — charging and discharging paused"`).
   - **Anti-fragmentatie (`min_charge_block_quarters = 2`):** geïsoleerde 1-kwartier `CHARGE`-spikes uit kwartierruis worden onderdrukt naar `HOLD` (of `EV_PAUSE`) en vastgelegd in `suppressed_charge_slots`, zodat Pass 2 en Pass 2.5 ze niet alsnog omslaan naar `DISCHARGE`. Deze onderdrukking wordt bewust overgeslagen bij:
     - voortzetting van een lopend `CHARGE`-blok (`prev_mode == CHARGE` op $`t = 0`$, bij opstarten hersteld uit SQLite `active_mode`),
     - `balancing_hard`, actieve `balancing_soft`-taper op $`t = 0`$, of een 1-kwartier `balancing_soft` top-up waarmee de accu daadwerkelijk op `>= max_soc_pct - 2%` uitkomt,
     - een negatieve spotprijs ($`p_{\text{buy}} < p_{\text{floor}}`$).
     Laadblokken worden nooit samengevoegd over een via forward-fill gedicht EPEX-gat heen.
2. **Pass 2 — Unmasking van PV-gemaskeerde en P75-drukke kwartieren:**
   - Wanneer de zon het grootste deel van het centrale dagdeelverbruik $`L_t`$ dekt (`net_load < 100 W`, bijvoorbeeld `PV = 600 W` om 18:00 bij `450 W` verbruik), óf wanneer het gekalibreerde **`P75`-bovenkwantiel** boven de zonvoorspelling ligt (`p75_w > pv_pred_w`), blijft $`d_{\text{house}, t}`$ in Pass 1 onder `0,025 kWh` en kiest Pass 1 `HOLD`, ook als de inkoopprijs hoog is en koken plotseling extra vraag trekt.
   - Omdat de Marstek in `DISCHARGE` (*Self-Consumption* met AstraMeter) eventueel PV-overschot ook automatisch opvangt, bepaalt Pass 2 voor elk dergelijk `HOLD`-kwartier (met `SoC > min_soc + 0,5%`, niet in `suppressed_charge_slots`, geen `EV_PAUSE` en geen harde balans-piekpauze) de drempelprijs `min_discharge_price`: de laagste `price_buy_eur` van een gepland `DISCHARGE`-kwartier vóór het eerstvolgende `CHARGE`-blok of een lege accu (of $`v_{\text{end}} + c_{\text{deg}}`$ als er geen is).
   - Zodra $`p_{\text{buy}, t} \ge \text{min\_discharge\_price}`$ óf (`SoC >= 95%` én $`p_{\text{buy}, t} > p_{\text{sell}, t} / \text{RTE} + c_{\text{deg}}`$), zet Pass 2 het kwartier om naar **`DISCHARGE`** (`"Self-consumption — PV charging + standby for peak demand"` bij PV-overschot, of `"Self-consumption — covering peak demand with solar"` bij een klein tekort).
3. **Pass 2.5 — Cutoff-hysterese op slot 0 (`mode_hysteresis_eur = 0,015`):**
   - Voorkomt dat kleine prijsschommelingen rond de economische grens register `44003` elk kwartier tussen `HOLD` en `DISCHARGE` laten klapperen.
   - Verzamelt `dis_prices` en `hold_prices` over de komende 12 uur, strikt vóór het eerstvolgende `CHARGE`-slot of een lege accu (`expected_soc <= min_soc + 0,5%`), en sluit `pv_unmasked_slots`, slots met `c_pv >= 0,025 kWh`, `suppressed_charge_slots`, `EXPORT` en `EV_PAUSE` uit.
   - Als `dis_prices` of `hold_prices` leeg is, of als `max(hold_prices) >= min(dis_prices)` (geïnverteerde grens), wordt hysterese overgeslagen. Anders geldt `cutoff = 0,5 * (min(dis_prices) + max(hold_prices))` en blijft `prev_mode` behouden wanneer $`\vert{}p_{\text{buy}, 0} - \text{cutoff}\vert{} < 0{,}015`$. Hysterese overschrijft nooit `EV_PAUSE`, `CHARGE`, `EXPORT`, `suppressed_charge_slots`, `balancing_hard` of `min_soc`.
4. **Pass 3 — Crash-vangnet `target_soc_pct` (`42011`) en uitleg:**
   - Voor elk `CHARGE`-kwartier wordt de geplande eind-SoC van het aaneengesloten `CHARGE`-blok bepaald en als crash-vangnet naar Modbus-register `42011` geschreven.
   - Register `42011` krijgt alleen `max_soc_pct` (`100%`) wanneer `balancing_hard` actief is, wanneer op $`t = 0`$ een `balancing_soft`-taper draait, of wanneer dat specifieke `CHARGE`-blok zelf op `>= max_soc_pct - 2%` eindigt. Voor een los nachtelijk arbitrageblok tijdens `balancing_soft` (terwijl de zon pas de volgende middag de 100% haalt) blijft `42011` begrensd op `ceil(expected_soc_einde_blok)`, zodat een containercrash tijdens dat blok de accu niet onnodig tot 100% vollaadt.

### 3.7 Toestandsmachine van de 5 standen

```mermaid
stateDiagram-v2
    [*] --> HOLD : Start / Vasthouden
    HOLD --> CHARGE : Goedkoop netladen of 100%-balans (buiten piek)
    HOLD --> DISCHARGE : Duur kwartier of PV/P75-unmasking bij piek
    HOLD --> EXPORT : Zeldzame lucratieve terugleverpiek (Force Discharge)
    DISCHARGE --> HOLD : Goedkoper blok, min SoC of harde balans-piekpauze
    DISCHARGE --> EXPORT : Terugleverpiek overstijgt huisvraag
    EXPORT --> DISCHARGE : Terugleverpiek voorbij, huispiek blijft
    EXPORT --> HOLD : Piek voorbij of min SoC bereikt
    CHARGE --> HOLD : Blok klaar, target SoC bereikt of balans-piekpauze
    CHARGE --> DISCHARGE : Directe overgang naar dure piek

    DISCHARGE --> EV_PAUSE : POST /api/ev charging=true (<1 s)
    EXPORT --> EV_PAUSE : POST /api/ev charging=true (<1 s)
    HOLD --> EV_PAUSE : POST /api/ev charging=true (<1 s)
    CHARGE --> EV_PAUSE : charging=true bij ev_block_grid_charging=true
    EV_PAUSE --> DISCHARGE : charging=false (+45 s debounce) of 12 u timeout -> duur kwartier
    EV_PAUSE --> HOLD : charging=false (+45 s debounce) of 12 u timeout -> vasthouden
    EV_PAUSE --> CHARGE : Goedkoop netlaadblok (bij ev_block_grid_charging=false)
```

---

## 4. Laag 3: Marstek Modbus TCP (`:502`) en veiligheidsmechanismen

Alle communicatie met de Marstek loopt via één TCP-verbinding op poort `502` (Unit ID `1`) in [modbus.py](../../src/venuspilot/modbus.py), geserialiseerd met een `asyncio.Lock`:

- **Client-instellingen (`pymodbus==3.16.3`):** gebruikt consequent `device_id=` (geverifieerd met een signature-contracttest tegen `AsyncModbusTcpClient`), `timeout=2.0 s`, `retries=0` en `reconnect_delay=0`. Door `reconnect_delay=0` herverbindt `pymodbus` niet stil op de achtergrond zonder opnieuw TCP keepalives in te stellen en de registercache te legen.
- **TCP keepalives en socket-opruiming:** direct na elke `connect()` zet de driver `SO_KEEPALIVE=1`, `TCP_KEEPIDLE=30` (op macOS `TCP_KEEPALIVE`), `TCP_KEEPINTVL=10` en `TCP_KEEPCNT=3` op de socket. Tussen opeenvolgende Modbus-requests zit standaard `inter_request_delay_ms = 50 ms`. Zowel `poll()` als `apply_mode()` sluiten de client bij elke fout of timeout direct met `close()`, zodat de 1-client Marstek nooit op een achtergebleven zombie-socket blijft hangen.
- **Plausibiliteitscontrole:** polls met `abs(ac_power_w) > 5000` (bijvoorbeeld sentinel `0x8000_0000`) of een batterijspanning buiten `[0, 100] V` worden direct verworpen en tellen mee voor `check_outage()` zodat een vastgelopen omvormer alsnog een storing meldt. Ook bij read-back controleert `apply_mode()` dat `0 <= soc_raw <= 100`; bij een out-of-range waarde (zoals `0xFFFF = 65535`) valt de controle terug op `soc_filter.last_valid_soc` of faalt de read-back direct, zodat een corrupt register nooit onterecht `target_reached=True` geeft.

### 4.1 Hardware-eisen en registermap (Marstek Venus E 3.0)

> [!IMPORTANT]
> - **Bedraad en firmware:** Modbus TCP werkt op de Marstek Venus E 3.0 alleen via een bedrade UTP-kabel vanaf firmware V144+.
> - **Firmware-updates:** werk eenmalig bij naar een stabiele V144+-versie en update daarna niet blind; Marstek wijzigt registeradressen soms tussen firmwareversies. Optioneel kan de accu na inrichting in de router van internet worden afgeschermd.
> - **Byte- en word-order (32-bits registers):** standaard Modbus big-endian bytes, big-endian words (MSW-first): `(reg[0] << 16) | reg[1]`.
> - **Celtemperatuur (`35010`):** bewust niet uitgelezen; in het 800 W-regime blijft de accu in een normale woonomgeving rond ~30 °C.

#### Leesregisters (elke 30 s gepolld)

| Adres | Type | Schaal | Eenheid | Betekenis |
| :--- | :--- | :--- | :--- | :--- |
| `32100` | `uint16` | `× 0,01` | `V` | Batterijspanning |
| `32101` | `int16` | `× 0,01` | `A` | Batterijstroom (`+` laden / `-` ontladen) |
| `32102–32103` | `int32` | `× 1` | `W` | Batterij DC-vermogen |
| `32104` | `uint16` | `× 1` | `%` | Ruwe State of Charge (gaat door `SocGlitchFilter`) |
| `32200` | `uint16` | `× 0,1` | `V` | AC-netspanning |
| `32202–32203` | `int32` | `× 1` | `W` | AC-vermogen omvormer (`+` laden / `-` ontladen; inverteerbaar via `ac_power_invert_sign`) |
| `33000–33001` | `uint32` | `× 0,01` | `kWh` | Cumulatief totaal geladen energie *(verifieer schaal `0.01` vs `0.1` en AC-vs-DC live met `probe-modbus`)* |
| `33002–33003` | `uint32` | `× 0,01` | `kWh` | Cumulatief totaal ontladen energie *(verifieer live met `probe-modbus` naast `32102` en `32202`)* |
| `35100` | `uint16` | `1` | code | Interne omvormerstatus |

#### Schrijf- en verificatieregisters

| Adres | Waarden | Functie |
| :--- | :--- | :--- |
| `42000` | `21930` (`0x55AA`) = AAN, `21947` (`0x55BB`) = UIT | RS-485 / externe Force Mode schakelaar |
| `42010` | `0` = Stop, `1` = Force Charge, `2` = Force Discharge | Force Mode opdracht |
| `42011` | `12..100` (`%`) | Target SoC crash-vangnet bij `CHARGE` |
| `42020` | `0..max_charge_w` (stappen van `50 W`, nooit boven limiet) | Force Charge doelvermogen |
| `42021` | `0..max_discharge_w` (stappen van `50 W`, nooit boven limiet) | Force Discharge doelvermogen (`EXPORT`) |
| `43000` | `0` = Manual, `1` = Self-Consumption (Anti-feed), `2` = Trade | Native werkmodus Marstek |
| `44002` | `0..max_charge_w` (stappen van `50 W`) | Max. laadvermogen in *Self-Consumption* |
| `44003` | `0..max_discharge_w` (`0` blokkeert ontladen) | Max. ontlaadvermogen in *Self-Consumption* |

### 4.2 Exacte schrijfvolgordes per stand

Alle vermogens worden afgerond via `BatteryConfig.round_power_w()` in stappen van `50 W`, met een harde bovengrens zodat afronding nooit boven `max_charge_w` of `max_discharge_w` uitkomt.

| Stand | Volledige registervolgorde | Gedrag van Marstek met AstraMeter |
| :--- | :--- | :--- |
| **`DISCHARGE`** | 1. `42010 = 0` (Force stop eerst)<br>2. `42000 = 0x55BB` (RS-485 uit)<br>3. `43000 = 1` (Self-Consumption)<br>4. `44002 = max_charge_w` (`800`)<br>5. `44003 = max_discharge_w` (`800`) | AstraMeter actief: ontlaadt tot `800 W` bij huisvraag en laadt gratis tot `800 W` bij PV-overschot. |
| **`HOLD` / `EV_PAUSE`** *(standaard: `max_discharge_zero`)* | 1. `42010 = 0` (Force stop eerst)<br>2. `42000 = 0x55BB` (RS-485 uit)<br>3. `43000 = 1` (Self-Consumption)<br>4. `44002 = max_charge_w` (`800`)<br>5. `44003 = 0` | AstraMeter actief: ontlaadt niet (`0 W`), maar vangt onverwacht PV-overschot nog steeds automatisch op. |
| **`HOLD` / `EV_PAUSE`** *(fallback: `force_standby`)* | 1. `42000 = 0x55AA`<br>2. `42010 = 0` | Alleen gebruiken als `probe-modbus --test-neutral` toont dat de firmware `44003 = 0` negeert. In `force_standby` wordt onverwacht PV-overschot in `HOLD` niet opgevangen. |
| **`CHARGE`** *(standaard: `enable_rs485_before_force_mode: true`)* | 1. `42020 = charge_w` (50 W-stap)<br>2. `42011 = target_soc` (crash-vangnet)<br>3. `42000 = 0x55AA`<br>4. `42010 = 1` (Force Charge als laatste) | Laadt geforceerd uit het net (en PV gaat mee). Stopt zelfstandig bij `target_soc`, ook als VenusPilot uitvalt. *(Verifieer `42000`/`42010`-volgorde live met `probe-modbus --test-charge-order`.)* |
| **`EXPORT`** *(standaard: `enable_rs485_before_force_mode: true`)* | 1. `42021 = discharge_w` (50 W-stap)<br>2. `42000 = 0x55AA`<br>3. `42010 = 2` (Force Discharge als laatste) | Ontlaadt geforceerd op `discharge_w`: dekt eerst de eigen huisvraag en levert het overschot terug aan het net. De firmware stopt zelfstandig (`42010 -> 0`) bij `min_soc_pct`. Bij verlaten van `EXPORT` wordt altijd eerst `42010 = 0` geschreven vóór `42000 = 0x55BB`. |

### 4.3 Per-register write-on-change, read-back en drift circuit breaker

```mermaid
sequenceDiagram
    participant Sched as Scheduler (15m / EV)
    participant Drv as MarstekModbusDriver
    participant Bat as Marstek Venus E 3.0 (:502)
    participant Hom as Homey Alert

    Sched->>Drv: apply_mode(ModeCommand)
    alt Alle registers matchen last_verified_registers
        Drv-->>Sched: Sla write over (per-register write-on-change)
    else DRY_RUN = true (Shadow Mode)
        Drv-->>Sched: Logt [SHADOW MODE] gewijzigde registers + reden (0 writes)
    else Live Modbus write (max 3 pogingen)
        Drv->>Bat: Lock + schrijf alleen gewijzigde registers in vaste volgorde
        Note over Drv: Wacht readback_delay_s (3,0 s)
        Drv->>Bat: Lock + lees 32104, 42000, 42010, 42011, 42020, 42021, 43000, 44002, 44003
        Bat-->>Drv: Actuele registerwaarden + SoC
        alt Registers kloppen (of CHARGE target / EXPORT min-SoC bereikt met 42010==0)
            Drv-->>Sched: Update last_verified_registers + reset drift/breaker -> OK
        else Mismatch
            Note over Drv: Wis last_verified_registers -> volgende poging schrijft volledige reeks
            Drv-->>Sched: Na 3 pogingen fout -> Homey alert (bij 3x op rij: circuit breaker OPEN)
        end
    end
```

- **Cold-start seeding en per-register diff (`last_verified_registers`):** de eerste succesvolle `poll()` vult `last_verified_registers`, zodat `42010 = 0` bij opstarten niet onnodig wordt geschreven als hij al `0` is. Na elke geslaagde read-back bewaart de driver de teruggelezen waarden van `42000`, `42010`, `42011`, `42020`, `42021`, `43000`, `44002` en `44003` (`42020..42021` in één 2-registerpakket). Een wissel tussen `DISCHARGE` en `HOLD` schrijft daardoor alleen register `44003`. `apply_mode()` slaat alleen over wanneer alle gewenste registerwaarden in `full_writes` exact overeenkomen met `last_verified_registers`.
- **30s drift-detectie en `_applying_mode`-guard:** elke `poll()` vergelijkt de 8 controleregisters met het laatst opgelegde commando, behalve zolang `_applying_mode` waar is (tijdens de `3,0 s` read-back pauze). Bij een externe wijziging wist de driver de cache en start hij herstel met exponentiële backoff (`30 s → 5 m → 15 m → 60 m`, gemeten via `time.monotonic()`).
- **EEPROM drift circuit breaker (`_last_attempted`):** faalt read-back 3 keer op rij voor hetzelfde commando, dan opent de circuit breaker en worden herstelwrites 60 minuten geblokkeerd (met één `CRITICAL` Homey-melding) om flash/EEPROM-slijtage te voorkomen. Omdat de reset is gekoppeld aan `_last_attempted` (en niet aan `_last_applied`), blijft de breaker dicht als hetzelfde falende commando een kwartier later opnieuw wordt aangeboden. De breaker en backoff resetten volledig bij: (a) een geslaagde read-back in `apply_mode()`, (b) een ander `ModeCommand`, (c) een weer overeenkomende `poll()`, (d) `POST /api/override` of `force=True`, of (e) één automatische herstelpoging na 60 minuten.
- **Slimme target-SoC & min-SoC read-back:** zodra de Marstek tijdens `CHARGE` de opgegeven `42011 TARGET_SOC` bereikt (of `>= 98%` bij `target == 100%`), of tijdens `EXPORT` op `min_soc_pct + 1%` komt, zet de firmware zelf `42010` terug naar `0`. Zowel read-back als drift-detectie zien dat als normale voltooiing.

### 4.4 BMS-glitchfilter en 100% LFP-celbalancering

- **BMS-glitchfilter (`SocGlitchFilter`):** incidentele `0%`-uitlezingen of sprongen groter dan `15%` binnen één 30s-poll worden genegeerd en op de laatst geldige SoC vastgehouden, totdat 3 opeenvolgende polls binnen `±2%` van elkaar liggen. De property `is_settled` blijft `False` zolang er na opstarten nog geen bevestigde waarde is vastgelegd, zodat een eerste `0%`-glitch nooit als geldige meting het RTE-anker in gaat.
- **Periodieke 100%-celbalancering (`BalanceMonitor`, volledig op `time.monotonic()`):**
  - **Dag 7–13 (soft trigger):** als het normale 36-uurs plan niet vanzelf `99,5%` SoC bereikt, voegt de LP een zachte doelbeperking met slack-variabele $`s \ge 0`$ ($`e_{t^*} + s \ge E_{\text{usable}} - 0{,}01`$, strafkosten $`10{,}0 \cdot s`$) toe. Daardoor blijft de LP altijd oplosbaar (nooit `INFEASIBLE`), ook op een korte horizon vóór 13:05 CET.
  - **Dag 14+ (hard trigger):** forceert `CHARGE` (`42011 = 100%`), maar pauzeert automatisch in `HOLD` tijdens prijspieken (`price_buy >= P75` én `> daggemiddelde + € 0,005`, berekend over de volledige 96-kwartier kalenderdag). De accu ontlaadt niet, behoudt zijn opgebouwde lading en hervat `CHARGE` zodra de piek voorbij is.
  - **Afrondvoorwaarden (`BalanceMonitor.observe`):** de 10-minuten taper-timer (`SoC >= 99%` én `abs(AC) <= 50 W`) en de cumulatieve 120-minuten veiligheidstimeout (`SoC >= 98%`, opgeslagen in SQLite `balance_high_soc_elapsed_s` bij ≥ 60 s voortgang of afsluiten) lopen uitsluitend in een actieve laadcontext:
    1. in stand `CHARGE`, of
    2. in `HOLD` of `DISCHARGE` met reëel PV-overschot (`> 100 W`), of
    3. wanneer de firmware tijdens `CHARGE` zelf `42010` op `0` heeft gezet bij `SoC >= 98%`.
    Tijdens een piekpauze in `HOLD` of een incidentele dip naar `97%` blijft de 120m-teller behouden; hij reset pas na 3 opeenvolgende polls `< 97%`. De 10m-tapertimer reset na 2 opeenvolgende polls met `abs(AC) > 80 W` (de tussenband `50–80 W` zet die streak niet terug op 0).

---

## 5. Opslag, zelfkalibratie, begrensde logging en rapportage (`storage.py`, `calibration.py`, `logging_utils.py`, `cli.py`, `regret.py`)

VenusPilot gebruikt **SQLite in WAL-mode** (`journal_mode=WAL`, `synchronous=NORMAL`, `busy_timeout=5000`, thread-safe via `RLock`, met dagelijkse `PRAGMA wal_checkpoint(TRUNCATE)` om `03:15`) met exact **4 begrensde tabellen** en ongeveer 200–300 writes per dag (`telemetry_15m` wordt alleen bij kwartier-rollover en `stop()` geflusht, niet elke 30 s). Alle zware SQLite-bewerkingen in asynchrone taken lopen via `asyncio.to_thread()`.

1. **`telemetry_15m`** (retentie 90 dagen, instelbaar via `storage.retention_days`): kwartiergemiddelden van P1 (`grid_avg_w` primair uit DSMR kWh-tellerdelta), werkelijke PV en ruwe PV-forecast (`NULL` wanneer de forecast ontbreekt, nooit `0.0`), Marstek AC-vermogen, start- en eind-SoC, cumulatieve kWh-tellers, EV-vlag, prijzen en modus.
2. **`calibration_state`**: actuele kalibratiewaarden (`load_profile_w` JSON, `load_profile_calibrated_blocks`, `base_load_w` = `night`-blok, `pv_factor`, `measured_rte`), RTE-anker (`rte_anchor_*`), balansstatus (`last_full_balance_at`, `balance_high_soc_elapsed_s`), herstelstatus (`active_mode`, `ev_charging`, `ev_charging_since`, `ev_release_at_utc`), dagmarkers (`last_insights_day`, `last_calibration_day`, `last_backup_day`), offline-caches (`cached_price_slots_json`, `cached_pv_forecast_json`, `last_full_day_buy_prices`, `last_plan_json`) en operationele dagtellers (`daily_counters_json`). Bij het inlezen controleert `load_calibration()` elke waarde met `math.isfinite()` en clampt op de geldige config-grenzen; corrupte ISO-timestamps worden door `_parse_iso()` veilig genegeerd.
3. **`daily_summary`**: één dagelijkse samenvattingsrij per lokale kalenderdag met `base_load_w` (`night`), `pv_factor`, `measured_rte`, `charged_kwh`, `discharged_kwh`, `savings_eur`, `pv_pred_kwh`, `pv_actual_kwh`, `pv_error_kwh`, `mode_switches`, `modbus_uptime_pct`, `balanced_full` (blijft behouden over herstarts via `last_full_balance_at`) en de operationele tellers `modbus_writes`, `bms_glitches` en `p1_stale_seconds`.
4. **`event_log`** (harde limieten: **max. 1.000 rijen** en **max. 30 dagen**, idempotent aangemaakt bij opstarten): begrensde persistente event-log voor `WARNING`/`ERROR`/`CRITICAL` plus gemarkeerde `INFO`-mijlpalen (`engine_start`, `engine_stop`, `mode_change`, `ev_pause`, `ev_resume`, `manual_override`, `balance_complete`, `daily_calibration`, `daily_backup`). Identieke `(component, level, message)`-meldingen binnen 5 minuten hogen `count` op en werken `last_seen_utc` bij in plaats van een nieuwe rij aan te maken. De limieten worden zowel bij wegschrijven als tijdens het `03:15`-onderhoud afgedwongen.

### 5.1 De 3 zelfkalibrerende parameters

| Parameter | Start | Clamp | Timing en voorwaarden | Exacte berekening |
| :--- | :---: | :---: | :--- | :--- |
| **`load_profile_w`** *(5 dagdelen + `P25`/`P50`/`P75`; `base_load_w` = `night`)* | `400/450/450/600/450 W` | Per blok (`[200, 700]` t/m `[200, 1500] W`; ook geclampt bij laden) | Dagelijks om **`03:15`** over de laatste **7 afgeronde lokale kalenderdagen**; per blok-dag **≥ 60% geldige kwartieren** (DST-exact) en **≥ 3 geldige dagen**; halveringstijd **`5,0 d`** | Reconstrueert per kwartier excl. EV: $`P_{\text{house}} = P_{\text{grid}} + P_{\text{pv,actual}} - P_{\text{batt,ac}}`$ ($`\ge 50\text{ W}`$, niet afgekapt op `800 W`; `batt_ac_avg_w IS NULL` overgeslagen zodra Modbus bestaat, bij koude start $`\le 2500\text{ W}`$). Ontbreken zowel `pv_actual_w` als `pv_forecast_raw_w`, dan wordt alleen tussen `00:00–05:00` lokaal `0 W` PV aangenomen (daarbuiten fail-closed overgeslagen). Neemt per `(dag, blok)` het rekenkundig daggemiddelde, weegt elke dag met $`w_k = 0{,}5^{\text{age}_k / 5}`$ (gisteren ≈ 2,3× dag 7; max. gewicht 1 dag = 20,8% < 25%), berekent gewogen `P25`/`P50`/`P75` (opgeslagen in `load_profile_quantiles_json`) en zet `load_profile_w` op **Tukey's trimean** (`0,25·P25 + 0,50·P50 + 0,25·P75`). Fallback bij `< 3` dagen: eerst de eerder gekalibreerde waarde van dat blok, dan gekalibreerde `night`, anders `block.default_w`. |
| **`pv_factor`** *(strikt fysiek)* | `0,85` | `[0,50, 1,30]` | Dagelijks om **`03:15`** over gisteren (max. 1×/dag); **≥ 60% volledige-dag forecastdekking** (DST-exact), **min. 1,0 kWh** ruwe forecast én **≥ 80% dekking** op daglichtkwartieren (`pv_raw > 20 W`) | $`\text{ratio} = \text{clip}(\text{kWh}_{\text{pv,actual,paired}} / \text{kWh}_{\text{pv,raw,paired}},\; 0{,}50,\; 1{,}30)`$, gevolgd door EWMA ($`\alpha = 0{,}10`$): $`\text{pv\_factor}_{\text{nieuw}} = 0{,}10 \cdot \text{ratio} + 0{,}90 \cdot \text{pv\_factor}_{\text{oud}}`$. `pv_error_kwh` in `daily_summary` wordt over dezelfde gepaarde kwartieren berekend. |
| **`measured_rte`** | `0,80` | `[0,74, 0,86]` | Gecheckt tijdens elke **`30 s` poll**; vereist **schone, bevestigde SoC** (`is_settled` én `soc_raw == soc_filtered`) én **rustige accu** (`ac_power_w is not None` én `abs(AC) <= 50 W`) of direct na 100%-balans; update pas bij **≥ 7 dagen én ≥ 15,0 kWh** geladen | Uit cumulatieve Marstek-tellers (`33000`/`33002`), SoC-gecompenseerd in AC-ontlaadbare kWh: $`\text{RTE}_{\text{window}} = \frac{\Delta E_{\text{dis}} + \Delta E_{\text{soc,ac}}}{\Delta E_{\text{chg}}}`$, EWMA ($`\alpha = 0{,}05`$). `measured_rte` en alle 4 ankersleutels worden in één atomaire transactie opgeslagen. |

- **Teller-reset en sanity check op `measured_rte`:** bij een negatieve tellerdelta ($`\Delta E_{\text{chg}} < 0`$ of $`\Delta E_{\text{dis}} < 0`$, bijvoorbeeld na een firmware-reset) of een venster-RTE buiten `[0,50; 1,00]` wordt alleen het anker gereset zonder `measured_rte` te wijzigen.
- **Standby-eigenverbruik in stille weken:** het eigenverbruik van de omvormer (`~10–12 W`, circa `1,8 kWh/week`) drukt de gemeten RTE in stille weken iets omlaag; de trage EWMA (`α = 0,05`) en de ondergrens `0,74` dempen dat effect.

### 5.2 Offline-caches, dagelijkse backup en CLI-rapportage

- **Persistente EPEX- en PV-cache:** verse fetches worden eenmalig weggeschreven naar `cached_price_slots_json` en `cached_pv_forecast_json`. Bij een herstart tijdens een externe storing herstelt `_restore_forecast_caches()` de slots vanaf vandaag `00:00` en splitst op `current_q`: oude ochtendgaten kunnen daardoor nooit de actieve avond- of morgenprijzen afkappen.
- **Operationele dagtellers (`daily_counters_json`):** `modbus_writes`, `bms_glitches` en `p1_stale_seconds` worden per lokale kalenderdag bijgehouden (maximaal 3 dagen), op de main event loop gekopieerd voor thread-safety en alleen bij kwartier-rollover, `03:15` en `stop()` opgeslagen.
- **Dagelijkse SQLite-backup (`03:20` lokaal):** draait op een worker-thread via een aparte verbinding met `PRAGMA query_only = ON` (zonder de hoofd-`RLock` te blokkeren), schrijft eerst naar `.tmp`, vervangt atomair via `os.replace()` naar `<storage.backup_dir>/venuspilot-YYYY-MM-DD.db` (standaard `/data/backups/`), ruimt `.tmp` bij fouten op en bewaart standaard de nieuwste `storage.backup_retention_days` (`7`) backups.
- **CLI-rapportage en diagnose (`python -m venuspilot.cli`):**
  - `report --days 7`: toont per dag en als totaal/gemiddelde de bruto en netto besparing (na `degradation_eur_per_kwh`), geladen/ontladen kWh, echte Modbus-writes, BMS-glitches, P1-stale-seconden en actuele kalibratie.
  - `regret --days 14 [--deg 0.03]`: read-only offline *regret*-analyse op echte `telemetry_15m`-data (werkt zowel in Shadow Mode als live; neemt dagen met `>= 72` geldige kwartieren mee). Vergelijkt domme 24/7 zelfconsumptie en VenusPilot (geplande standen én, indien live, gemeten `batt_ac_avg_w`) tegen een *perfect-foresight* LP-orakel (`_solve_lp`) op jouw werkelijke huislast en PV-opwek, inclusief PV-voorspelfout (`MAE`/`bias`) en dagdeel-afwijkingen.
  - `plan-once --soc 50 [--ev]`: haalt live 15m EPEX (`include_past_today=True` voor volledige dagreferentie) en Open-Meteo op en print de eerste 32 kwartieren van het LP-plan.
  - `probe-modbus [--test-neutral] [--test-charge-order]`: controleert live de verbinding, schaalfactoren van `33000–33003`, `44003 = 0` en de `42000`/`42010`-volgorde.
  - `probe-homey`: read-only check van Bearer token, alle 7 AVD-capabilities en 1 Insights-log.

### 5.3 Begrensde logging in drie lagen (`logging_utils.py`)

1. **In-memory ringbuffer (`RingBufferLogHandler`):** thread-safe `collections.deque(maxlen=500)` op de `venuspilot`-logger. Slaat alleen `WARNING`/`ERROR`/`CRITICAL` en gemarkeerde `INFO`-mijlpalen (`extra={"event": "..."}`) op — gewone 30s-poll `INFO`-ruis blijft eruit. Dedupliceert herhalingen van `(logger_name, level, message)` binnen 5 minuten (`count` + `last_seen_utc`), kapt tracebacks af op de **laatste 15 regels** (zonder locals), en maskeert geheimen (`X-API-Key`, `Authorization: Bearer`, `token=`, `WEBHOOK_SECRET`, `HOMEY_API_KEY` en geregistreerde literals → `***`) in zowel berichten als tracebacks.
2. **Begrensde SQLite `event_log`:** slaat belangrijke/mijlpaal-events persistent op met 5-minuten deduplicatie en harde limieten (**1.000 rijen** / **30 dagen**), met recursiebeveiliging als SQLite zelf een fout logt.
3. **Docker log-rotatie en foutafhandeling:** alle drie de containers draaien met `json-file` log-rotatie (`max-size: 10m`, `max-file: 5`), stdout-logging loopt via `SanitizingFormatter`, en ongevangen fouten op modulegrenzen worden gelogd met `logger.exception(...)`.

---

## 6. Dagelijkse ritmiek, API, Homey-koppeling en faalmodus-matrix

### 6.1 Tijdslijn, HTTP-API en Homey-koppeling (`scheduler.py`, `homey.py`, `api.py`)

- **Elke 30 s (`poll_once`):**
  1. Pollt `p1-bridge` (`?allow_stale=true`, valideert `math.isfinite()` op `power_w` en de kWh-tellers) en handelt bij kwartierwissel de rollover en `daily_counters_json`-flush af.
  2. Pollt Marstek Modbus (`32100–44003`), voert drift-detectie uit en controleert of een handmatige override is verlopen (zodat een verlopen override binnen maximaal 30 s terugkeert naar `AUTO`).
  3. Werkt `BalanceMonitor` en `measured_rte` bij (met `soc_is_clean = soc_filter.is_settled and soc_raw == soc_filtered`).
  4. Voert de EV-safetycheck en optionele Homey live PV-poll uit (beide apart verpakt in `try/except`, zodat kwartier-aggregatie in stap 5 nooit wordt overgeslagen).
- **Elke 60 s (en bij moduswissel):** pusht de 7 velden (`SoC`, `Power`, `Mode`, `Base load` = `night`-blok, `PV-factor`, `RTE`, `Savings today`) via `PUT /api/manager/devices/device/<quote(id)>/capability/<quote(cap)>` naar het Homey Advanced Virtual Device. Zolang er bij opstarten nog geen eerste Modbus-telemetrie is (`latest_telemetry is None`), wordt de push overgeslagen om geen valse `0%` SoC-dip in Homey Insights te schrijven. Met `homey_power_invert_sign: true` wordt alleen het gepushte AVD-vermogen omgekeerd (`+ ontladen / - laden`). Alerts gaan via `GET <HOMEY_BASE_URL>/webhook?event=<event>&tag=<bericht>` (configureerbaar via `homey_webhook_path`, 30 min strikt monotonische cooldown).
- **Elk kwartier (`:00/:15/:30/:45 + 3s`):** ververst externe EPEX- en Open-Meteo-data onder `_fetch_lock` **vóórdat** `_plan_lock` wordt opgepakt, zodat een trage externe API `POST /api/ev` niet blokkeert. Daarna draait `build_plan()` via `asyncio.to_thread()`, past Modbus per-register write-on-change toe en verstuurt eventuele Homey-pushes en alerts pas ná het vrijgeven van `_plan_lock`.
- **HTTP-API en interactieve OpenAPI/Swagger (`venuspilot`, poort `8080`):**
  - `GET /docs`, `GET /redoc`, `GET /openapi.json`: volledige interactieve Swagger UI (met `APIKeyHeader` **Authorize**-knop voor `X-API-Key`), ReDoc en OpenAPI-schema voor elk endpoint, inclusief getypeerde Pydantic-modellen, voorbeelden en foutcodes (`401`, `409`, `422`, `503`).
  - `GET /health`: geeft HTTP `200` (of `503` als taken dood zijn of `last_poll_attempt_at` / `last_plan_attempt_at` te oud zijn buiten de 120s opstartperiode).
  - `GET /api/status`: volledig JSON-overzicht van modus, EV, override, `circuit_breaker_open`, `days_since_balance`, batterijtelemetrie, P1, kalibratie (`load_profile_w`, `load_profile_quantiles`, `base_load_w`, `pv_factor`, `measured_rte`) en besparing vandaag.
  - `GET /api/schedule`: single-request JSON-payload met het actuele 36-uurs plan plus alle statusvelden voor de widget.
  - `GET /schedule`: lichte HTML/SVG-pagina zonder externe CDN's voor het Homey Dashboard. Haalt alle gegevens in één aanroep op via `GET /api/schedule`, tekent de prijsbalken en een vloeiende verwachte SoC-lijn (`preserveAspectRatio="xMidYMid meet"`) uitsluitend met `createElement`/`createElementNS`/`textContent` (nul `innerHTML`) en toont actieve statusbadges (`SHADOW MODE`, `EV_PAUSE`, `OVERRIDE`, `Modbus Circuit Breaker OPEN`).
  - `GET /api/logs`, `POST /api/ev` en `POST /api/override`: authenticatie uitsluitend via header `X-API-Key` met `hmac.compare_digest` op UTF-8 bytes (geen crash op non-ASCII headers; geen `?token=` in URL's en `uvicorn` met `access_log=False`). Payloads weigeren `NaN`/`Infinity` (`allow_inf_nan=False`), en ongeldige raw-bytes in validatiefouten worden gesanitiseerd naar HTTP `422`. Bij een lege `WEBHOOK_SECRET` logt Shadow Mode een `WARNING`; in live mode (`DRY_RUN=false`) zijn alle drie endpoints fail-closed (`HTTP 503`).
    - `GET /api/logs`: read-only log-query over `source=all|memory|db|docker` (default `all`, gededupliceerd tussen RAM en SQLite), `level=WARNING|INFO|ERROR|CRITICAL` (default `WARNING`), optionele `component`-filter en `limit` (default `100`, hard geclampt op `500`). SQLite-reads lopen via `asyncio.to_thread()`; `source=docker` geeft host-instructies terug zonder de Docker-socket aan te spreken.
    - `POST /api/ev`: `{"charging": true}` schakelt direct (`< 1 s`) naar `EV_PAUSE` en slaat `ev_charging_since` op; `{"charging": false}` slaat `ev_release_at_utc` op en laat na `45 s` los. Met `ev_device_id` geconfigureerd pollt VenusPilot de laadpaal ook in rust (`180 s`, om gemiste starts op te vangen) en tijdens `EV_PAUSE` (`600 s`, overgeslagen zodra de release-debounce al loopt); bovendien heft `ev_max_pause_hours: 12` een vastgelopen pauze altijd op met een alert.
    - `POST /api/override`: accepteert `AUTO`, `CHARGE`, `HOLD`, `DISCHARGE` en `EXPORT` (met optionele `discharge_power_w`), reset de Modbus drift circuit breaker en weigert `mode="EV_PAUSE"`, `mode="CHARGE"` met `charge_power_w=0` en `mode="EXPORT"` met `discharge_power_w=0` met HTTP `422`. Bij actieve EV-laadsessie én `ev_block_grid_charging=true` wordt `CHARGE` geweigerd met HTTP `409 Conflict` (tenzij `force: true`). Verlopen overrides worden direct verborgen in `/api/status` en `/api/schedule` en binnen 30 s opgeruimd in `poll_once()`.
- **24/7 liveness (`/health` en interne watchdog):** elke achtergrondtaak heeft een `try/except`-lus en een `done_callback` die bij een onverwachte exit `SIGTERM` stuurt. Omdat Docker `restart: unless-stopped` een `unhealthy` container niet zelf herstart, bewaakt `_watchdog_loop` elke 30 s de monotonische `last_poll_attempt_at` (`< 120 s`) en `last_plan_attempt_at` (`< 25 min`). Beide timestamps worden in `finally:` bijgewerkt, zodat een tijdelijk uitgeschakelde Marstek of falende LP geen crash-loop geeft. Blijft een **vastgelopen achtergrondtaak** na de opstartperiode van 120 s langer dan 5 minuten hangen, dan stuurt de watchdog zelf `SIGTERM` voor een schone herstart door Docker.
- **Nachtelijk onderhoud (`_daily_maintenance_loop`, lokale tijd):**
  - **`03:10`:** 7-dagen Homey Insights sync (`last_insights_day` wordt pas na een geslaagde sync vastgelegd).
  - **`03:15`:** kalibratie van `load_profile_w` en `pv_factor`, opslaan van `daily_summary`, opschonen van `telemetry_15m > 90 d` en `event_log` (`> 1.000` rijen / `> 30 d`) en `PRAGMA wal_checkpoint(TRUNCATE)` (`last_calibration_day` wordt vooraf vastgelegd tegen dubbele `pv_factor` EWMA).
  - **`03:20`:** atomaire SQLite-backup (`last_backup_day` wordt pas na een geslaagde backup vastgelegd).
- **CI (`.github/workflows/ci.yml`):** draait op `ubuntu-latest` (`linux/amd64`, Python 3.12) met `permissions: contents: read`. Verifieert `pip install --require-hashes --no-deps -r requirements.lock` + `pip check`, installeert dev-tools met constraints uit de lockfile (`/tmp/constraints.txt`), controleert `compileall`, `ruff check`, `config/config.yaml.example`, Markdown-tabellen en GitHub-veilige MathJax-syntax (over zowel `README.md`, `docs/*.md` als `docs/nl/*.md`) en `pytest -v`.

### 6.2 Faalmodus-matrix

| Storing | Direct gedrag van het systeem | Melding en herstel |
| :--- | :--- | :--- |
| **VenusPilot-container crasht tijdens `CHARGE`** | Marstek laadt door tot maximaal `42011 TARGET_SOC` (blok-eind SoC of 100% bij balans) en stopt dan zelf (`42010 -> 0`). | Docker herstart `venuspilot` (`restart: unless-stopped`); `active_mode`, `balance_high_soc_elapsed_s` en EPEX/PV-caches worden uit SQLite hersteld. |
| **Stille hang / deadlock van een achtergrondtaak** | `/health` geeft HTTP `503`; na `> 5 min` op `last_poll_attempt_at` of `last_plan_attempt_at` stuurt de interne watchdog `SIGTERM`. | Schone proces-exit met SQLite-flush zodat Docker `restart: unless-stopped` de container herstart. |
| **Homey Energy Dongle offline of corrupte DSMR-frames** | `p1-bridge` weigert non-ASCII bytes (`>= 0x80`), lege of corrupte checksums (`allow_empty_crc=False`, `bang+5`) en spikes `> 30 kW`; na `15 s` (monotonic) volgt HTTP `503` (of `0 W` bij `stale_http_mode=zero`) + reconnect backoff (`1–30 s`). | Na `60 s` stuurt VenusPilot een Homey-alert en herstelmelding; `QuarterAccumulator` verwerpt post-outage meterstanden (`> 90 s` van kwartiereinde). |
| **Marstek Modbus TCP (`:502`) onbereikbaar of registerfout** | Socket sluit direct bij fout/timeout (`timeout=2s, retries=0, reconnect_delay=0`, TCP keepalive). Bij 3× mislukte read-back op hetzelfde commando opent de drift circuit breaker (60 min pauze, `_last_attempted` voorkomt reset-lus). | `modbus_outage` alert na `180 s` (ook bij aanhoudende sentinelwaarden; geen watchdog-restart zolang de poll-lus loopt); `CRITICAL` alert bij open breaker; automatische herstelpoging na 60 min of bij nieuwe modus/override. |
| **EnergyZero API onbereikbaar, `NaN` of tijdgat** | Losse `NaN`/`null`-items worden overgeslagen; 1–2q gaten worden forward-filled, grote gaten getrunceerd; bij opstarten op gecachte prijzen kapt een oud ochtendgat actieve avond-/morgenprijzen niet af. | Legacy-endpoint fallback, SQLite-cache en `last_full_day_buy_prices`; elk uur (en elk kwartier na 13:05 CET) wordt opnieuw geprobeerd. |
| **EPEX-cache leeg (> 36 u) of `linprog`-fout** | Harde fallback naar **`DISCHARGE`** (normale zelfconsumptie) zonder crash of vastzittende oude stand. | Logt `ERROR`/`WARNING` en stuurt één Homey-alert (`epex_cache_empty` of `planner_error`, 30 min monotonische cooldown). |
| **Homey Pro herstart of onbereikbaar** | `p1-bridge`, `astrameter` en `venuspilot` draaien zelfstandig door op Proxmox; Homey-fouten in `poll_once()` verstoren de kwartier-aggregatie niet. | Optionele Homey EV-polling (`180 s` in rust / `600 s` actief) vangt gemiste EV-starts en -stops op, met 12 u harde `EV_PAUSE`-timeout als vangnet. |
| **BMS meldt `0%` SoC of sentinelwaarden (`65535`, `-2^31 W`)** | `SocGlitchFilter` houdt laatst geldige SoC vast tot 3 polls binnen `±2%` (`is_settled` voorkomt valse start-`0%` in RTE); `poll()` weigert `abs(ac_w) > 5000` / `batt_v` buiten `[0, 100] V`; read-back weigert `soc_raw` buiten `[0, 100]`. | Geen foutieve `CHARGE`-trigger, geen valse `target_reached`, geen corrupt RTE-anker en geen `0%`-dip bij opstarten in Homey Insights. |
