# VenusPilot

VenusPilot is een lokale regelaar voor de Marstek Venus E 3.0 thuisbatterij, gebouwd voor Docker (bijvoorbeeld op Proxmox) in combinatie met AstraMeter en Homey Pro / Self-Hosted.

Het idee is simpel: de batterij vullen met eigen zonnestroom of goedkope netstroom, en die energie gebruiken wanneer stroom het duurst is. Voor een paar cent verschil blijft hij gewoon stil staan, zodat je de accu niet onnodig verslijt.

## Hoe het werkt

### Twee snelheden
De aansturing is opgesplitst in twee losse taken:

- **Elke seconde:** het netto verbruik van de slimme meter wordt continu uitgelezen. Gaat de waterkoker aan of trekt er een wolk voor de zon, dan regelt de batterij binnen ongeveer een seconde bij om het verbruik op nul te houden.
- **Elk kwartier:** de planner kijkt tot 36 uur vooruit met echte kwartierprijzen (inclusief die van morgen zodra ze rond 13:05 bekend zijn) en een lokale zonvoorspelling. Zo weet hij niet alleen wat stroom nu kost, maar ook hoeveel zon er nog aankomt.

### Rekenwerk in plaats van AI
De planning is geen zwarte doos, maar een gewone wiskundige berekening. Bij elk kwartier tellen de werkelijke kosten mee: het omzettingsverlies van de batterij, een vast bedrag voor slijtage (`€ 0,06/kWh`), een kleine extra marge en aparte prijzen voor inkopen en terugleveren (ook bij negatieve prijzen). De batterij laadt alleen uit het net als het prijsverschil die kosten ook echt goedmaakt.

Per kwartier kiest VenusPilot een van vier standen:

- **Laden (`LADEN`):** goedkope of negatieve stroom uit het net halen voor een duurdere piek later, maar alleen zoveel als er nog bij past naast de verwachte zon.
- **Ontladen (`ONTLADEN`):** opgeslagen stroom inzetten tijdens de duurste kwartieren van de dag.
- **Vasthouden (`NEUTRAAL`):** de lading bewaren voor later. Schijnt de zon toch harder dan verwacht, dan wordt dat overschot nog steeds automatisch opgeslagen.
- **EV-pauze (`EV-PAUZE`):** schakelt direct in zodra de auto begint te laden, zodat de thuisbatterij niet met extra omzettingsverlies leegloopt in de auto.

Kleine prijsschommelingen worden genegeerd, zodat de accu niet om het kwartier heen en weer schakelt.

### Past zich vanzelf aan
Je hoeft geen weekschema's of feestdagen in te vullen. Op basis van de afgelopen week leert VenusPilot hoeveel stroom je gemiddeld gebruikt in vijf dagdelen: nacht, ochtend, middag, avondpiek en late avond. Een avondje uit eten of een losse wasdag verandert weinig, maar draait tijdens een hittegolf elke middag de airco, dan schuift de planning binnen een paar dagen mee. Op eenzelfde manier houdt hij bij hoeveel je panelen echt opwekken vergeleken met het weerbericht, en hoe efficiënt de batterij in de praktijk is.

### Lokaal en veilig
Alles draait op je eigen netwerk. Bij het laden uit het net geeft VenusPilot altijd een maximaal stoppercentage rechtstreeks door aan de batterij. Valt je server of het internet uit, dan stopt de batterij zelf en valt alles terug op normaal eigenverbruik. Na elke schakeling controleert de software of de batterij ook echt heeft geluisterd.

Elke een à twee weken laadt hij de accu een keer helemaal vol tot 100% om de cellen in balans te houden. Dat doet hij bij voorkeur op zonnige of goedkope momenten, en hij pauzeert als er een prijspiek tussendoor komt. In het dashboard zie je per tijdsblok in gewone taal waarom die stand is gekozen.

Een paar beperkingen zijn er natuurlijk ook: op de eerste dag van een hittegolf of bij een onverwachte kookavond weet VenusPilot niet vooraf dat je meer gaat verbruiken. Hij rekent wel elk kwartier opnieuw vanaf het echte accupercentage. Verwacht geen geldmachine, maar een systeem dat rustig en voorspelbaar uit de batterij haalt wat er realistisch in zit.

## Technische opzet

Het geheel bestaat uit drie containers:

1. **`p1-bridge`** (`0.0.0.0:8081`, op de host alleen `127.0.0.1:8081`)
   Leest via een auto-reconnecting WebSocket de rauwe DSMR-stroom van de Homey Energy Dongle, berekent het gesaldeerde netto vermogen (`1-0:1.7.0 - 1-0:2.7.0`) en serveert dit op `/api/p1`. Omdat dit een losse container is, onderbreken updates van `venuspilot` de 1-seconde-lus niet.
2. **`astrameter`** (`network_mode: host`)
   Emuleert een virtuele Marstek CT002 over UDP op basis van `http://127.0.0.1:8081/api/p1`. De Marstek draait in *Zelfconsumptie* en regelt zelf in ongeveer 0,6 tot 1,0 seconde naar nul-op-de-meter.
3. **`venuspilot`** (poort `8080` + SQLite WAL)
   - Haalt 15-minuten EPEX-prijzen (96 per dag via EnergyZero Public v1) en Open-Meteo 15m GTI op, en cachet beide in SQLite zodat herstarts tijdens een tijdelijke API-storing gewoon kunnen doorplannen.
   - Berekent elk kwartier (`:00/:15/:30/:45 + 3s`) en bij EV-events het 36-uurs plan met SciPy HiGHS (lineaire programmering) in AC-ontlaadbare kWh (`0..4,70 kWh` over `12%..100%` SoC). Standaard ingesteld op 2027 Zonneplan-tarieven (`1.21 * epex + 0.1265` inkoop, `epex + 0.0200` teruglevering) en `€ 0,06/kWh` afschrijving per ontladen kWh. (`allow_grid_export_arbitrage` is fail-closed geblokkeerd op 800 W.)
   - Stuurt de Marstek aan via Modbus TCP (`:502`, met `reconnect_delay=0` en TCP-keepalives) met `42011 TARGET_SOC` als vangnet, read-back controle, drift circuit breaker, een BMS 0%-glitchfilter en 7–14-daagse 100%-celbalancering.
   - Kalibreert het 5-dagdelenprofiel (`load_profile_w`, mediaan van 7 daggemiddelden), de fysieke `pv_factor` en de SoC-gecompenseerde `measured_rte` in SQLite (WAL, 3 tabellen), en maakt dagelijks om `03:20` een schone SQLite-backup (7 dagen bewaard).
   - Pusht 7 waarden (waarbij `Base load` het nachtblok is) naar een Homey Advanced Virtual Device via een Homey Local API Key, en biedt `/schedule` aan als iframe voor het Homey Dashboard (1 request met SoC-lijn, 5-dagdelenprofiel, balans-status en actieve waarschuwingsbadges zoals `Modbus Circuit Breaker OPEN`).

## Documentatie

- [Technische documentatie](docs/architecture_and_control.md): uitgebreide uitleg over de drie lagen, DSMR/CRC16, tariefformule, LP-model, PV-unmasking, Modbus TCP registermap en schrijfvolgordes, watchdogs, celbalancering, kalibratie en storingsafhandeling.
- [30-daags simulatieverslag](docs/simulation_report.md): resultaten over 7 scenario's (Winter, Zomer, Lente+EV, Vlak, Extreem, Hard-balance en Zomer+Airco; 20.160 kwartieren), na te draaien met `python scripts/simulate.py`.

## Installatie (Proxmox / Docker)

### 1. Marstek-app en configuratie

Stel een paar dingen eenmalig in via de Marstek-app voordat je koppelt:
- **Vermogenslimiet:** zet het maximale laad- en ontlaadvermogen op `800 W` als de accu op een gedeelde 16 A groep zit.
- **Back-up / off-grid poort:** zet uit als je die niet gebruikt (scheelt sluipverbruik).
- **Bluetooth:** zet na de eerste setup uit. Alles loopt verder via bedrade UTP en firmware V144+.
- **Firmware:** werk eenmalig bij naar een stabiele V144+-versie en update daarna niet zomaar. Eventueel kun je de accu in je router blokkeren van internet.

Kopieer daarna de voorbeeldbestanden:

```bash
cp .env.example .env
cp config/config.yaml.example config/config.yaml
cp config/astrameter/config.ini.example config/astrameter/config.ini
```

Vul in `.env` het volgende in:
- `MARSTEK_HOST` (vast IP van de bedrade Marstek Venus E 3.0)
- `HOMEY_DONGLE_WS_URL` (zet eerst de Local API aan op de Homey Energy Dongle)
- `HOMEY_BASE_URL`, `HOMEY_API_KEY` en `HOMEY_AVD_DEVICE_ID`
- `WEBHOOK_SECRET` (willekeurige sleutel; verplicht zodra `DRY_RUN=false`, anders weigeren de endpoints met HTTP `503`)
- Laat `DRY_RUN=true` staan voor de eerste dag (Shadow Mode).

Pas in `config/config.yaml` aan:
- `location` (latitude/longitude) en `pv_planes` (`kwp`, `tilt`, `azimuth`, waarbij `0 = Zuid`, `-90 = Oost`, `+90 = West`)
- `homey.avd_capabilities` en optioneel `homey.insights`
- Zet `planner.ev_block_grid_charging: true` als je laadpaal op een 1-fase aansluiting of gedeelde groep zonder dynamische load-balancing zit.

### 2. Verbinding testen (vóór live-gang)

Bouw de image en controleer of Modbus en de Homey Local API goed reageren:

```bash
docker compose build p1-bridge
docker compose run --rm venuspilot python -m venuspilot.cli probe-modbus
docker compose run --rm venuspilot python -m venuspilot.cli probe-homey
```

Optioneel kun je twee korte tests draaien die de oorspronkelijke registers daarna weer terugzetten:
- `--test-neutral` om te kijken of `44003 = 0` het ontladen daadwerkelijk stopt in Zelfconsumptie.
- `--test-charge-order` om te testen of `42000 = 0x55AA` vóór of ná `42010 = 1` geschreven moet worden.

```bash
docker compose run --rm venuspilot python -m venuspilot.cli probe-modbus --test-neutral --test-charge-order
```

### 3. Starten in Shadow Mode (dag 1)

```bash
docker compose up -d
```

Controleer daarna:
- `p1-bridge` health: `curl http://127.0.0.1:8081/health`
- `astrameter` dashboard: `http://<proxmox-ip>:52500`
- `venuspilot` status en widget: `http://<proxmox-ip>:8080/schedule` en `/api/status`
- Homey AVD ontvangt de 7 velden (met modus `SHADOW: ...`).

### 4. Homey Flows

1. **EV-laadpaal naar VenusPilot:**
   - *ALS* laadpaal start: `POST http://<proxmox-ip>:8080/api/ev` met header `X-API-Key: <WEBHOOK_SECRET>` en JSON-body `{"charging": true}`. Schakelt binnen een seconde naar `EV-PAUZE`. De query-parameter `?token=` is bewust verwijderd zodat het geheim niet in logs terechtkomt.
   - *ALS* laadpaal stopt: zelfde URL en header met body `{"charging": false}`. Laat na 45 seconden weer los (de timer blijft bewaard bij een herstart).
   - Vul bij voorkeur ook `homey.ev_device_id` in `config/config.yaml` in, zodat VenusPilot gemiste starts (elke 180s) en gemiste stops (elke 600s) zelf opvangt.
2. **Pushmeldingen (Homey Pro 2023+ / Self-Hosted):**
   - VenusPilot roept `GET http://<homey-ip>/webhook?event=venuspilot_alert&tag=<bericht>` aan.
   - *ALS* Logic Webhook `venuspilot_alert` wordt ontvangen: stuur een pushmelding met de tag.
3. **Homey Dashboard:**
   - Voeg een web-widget (iframe) toe met `http://<proxmox-ip>:8080/schedule`. Dit werkt alleen lokaal op je LAN of via Tailscale. Let op mixed-content meldingen als je het dashboard via `https://` opent.

### 5. Live gaan (dag 2+)

Zet `DRY_RUN=false` in `.env` en herstart alleen `venuspilot`. `p1-bridge` en `astrameter` draaien gewoon door:

```bash
docker compose up -d venuspilot
```

### 6. Weekrapportage en beheer

Met het CLI-rapport zie je direct per dag de bruto en netto besparing (na `€ 0,06/kWh` afschrijving), echte Modbus register-writes (EEPROM-slijtagecheck), onderdrukte BMS-glitches, P1-stale-seconden en de actuele kalibratie:

```bash
docker compose run --rm venuspilot python -m venuspilot.cli report --days 7
```

Na enkele dagen Shadow Mode of live draaien kun je met een offline *regret*-analyse op je echte `telemetry_15m`-data direct zien hoeveel euro VenusPilot overlaat ten opzichte van een theoretisch *perfect-foresight* LP-orakel (en optioneel testen wat een lagere afschrijvingsdrempel zoals `--deg 0.03` doet):

```bash
docker compose run --rm venuspilot python -m venuspilot.cli regret --days 14
docker compose run --rm venuspilot python -m venuspilot.cli regret --days 14 --deg 0.03
```

Dagelijkse backups komen automatisch om `03:20` in `/data/backups/venuspilot-YYYY-MM-DD.db` (laatste 7 dagen bewaard).

## Lokaal ontwikkelen en testen

GitHub Actions (`.github/workflows/ci.yml`) draait bij elke push op `ubuntu-latest` (`linux/amd64`, Python 3.12) de strenge lockfile-installatie (`--require-hashes --no-deps`), `compileall`, `ruff check`, `config.yaml.example`-validatie, Markdown/LaTeX-controle en `pytest -v`.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install --require-hashes --no-deps -r requirements.lock
pip install pytest pytest-asyncio respx ruff
PYTHONPATH=src pytest -v
ruff check src tests scripts
```
