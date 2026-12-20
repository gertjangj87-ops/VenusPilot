# VenusPilot

Headless tactisch & strategisch aansturingssysteem voor de **Marstek Venus E 3.0**, ontworpen om samen te werken met **AstraMeter** (operationeel, 1s nul-op-de-meter over UDP) en **Homey Pro / Self-Hosted** (presentatie, Insights, meldingen en EV-status).

## Architectuur in 3 lagen

1. **`p1-bridge` (Docker, `0.0.0.0:8081` → host `127.0.0.1:8081`):** Leest via een auto-reconnecting WebSocket de lokale DSMR-stroom van de **Homey Energy Dongle**, berekent strikt het gesaldeerde netto-vermogen (`1-0:1.7.0 - 1-0:2.7.0`) en serveert dit op `/api/p1`. Draait los van `venuspilot` zodat updates nooit de 1-seconde-lus onderbreken.
2. **`astrameter` (Docker, `network_mode: host`):** Emuleert een virtuele Marstek CT002 over UDP op basis van `http://127.0.0.1:8081/api/p1`. De Marstek draait in *Zelfconsumptie* en regelt zelf in ~0,6–1,0s nul-op-de-meter.
3. **`venuspilot` (Docker, poort `8080` + SQLite WAL):**
   - Haalt echte **15-minuten EPEX-prijzen** (96/dag via EnergyZero Public v1) en **Open-Meteo 15m GTI** op.
   - Berekent elk kwartier (`:00/:15/:30/:45 + 3s`) en bij EV-events het 36-uurs plan via SciPy HiGHS LP direct in AC-ontlaadbare kWh (`0..4,70 kWh` over `12%..100%` SoC) met 2027 Zonneplan-tarieven (`1.21 * epex + 0.1265` inkoop, `epex + 0.0200` teruglevering) en `€ 0,06/kWh` afschrijving per ontladen kWh.
   - Schakelt de Marstek via **Modbus TCP (:502)** tussen `ONTLADEN`, `NEUTRAAL`, `EV-PAUZE` en `LADEN` (incl. `42011 TARGET_SOC` crash-vangnet, read-back verificatie, BMS 0%-glitchfilter en 7–14d 100%-celbalancering).
   - Kalibreert dagelijks/wekelijks een **5-dagdelen verbruiksprofiel (`load_profile_w`: mediaan van 7 daggemiddelden voor `nacht`, `ochtend`, `middag`, `avondpiek`, `late_avond`)**, fysieke `pv_factor` en SoC-gecompenseerde `measured_rte` in SQLite (WAL, 3 tabellen).
   - Pusht 7 waardes (met `Base load` = `nacht`) naar jouw **Homey Advanced Virtual Device** via Homey Local API Key en biedt `/schedule` als Homey Dashboard iframe.

## Documentatie

* **[Diepgaande aansturingsdocumentatie](docs/architecture_and_control.md)** — volledige technische uitleg van de 3 lagen, DSMR/CRC16 P1-bridge, 2027 Zonneplan tariefformule, LP-wiskunde, PV-unmasking, Marstek Modbus TCP registermap + schrijfvolgordes, watchdogs, celbalancering, zelfkalibratie en faalmodus-matrix.
* **[30-daags simulatieverslag](docs/simulation_report.md)** — gesloten-lus resultaten over 7 scenario's (Winter, Zomer, Lente+EV, Vlak, Extreem, Hard-balance, Zomer+Airco; 20.160 kwartieren), reproduceerbaar met `python scripts/simulate.py`.

## Snelstart (Proxmox / Docker)

### 1. Eenmalige Marstek-app & configuratie voorbereiden

**Stel eerst eenmalig in de Marstek-app in (vóór koppeling):**
- **Harde vermogenslimiet:** zet het maximale laad-/ontlaadvermogen in de Marstek-app op **`800 W`** bij aansluiting op een gedeelde 16 A eindgroep (hardwarematig veiligheidsplafond).
- **Back-up / off-grid poort:** zet **uit** als je deze niet gebruikt (verlaagt standby-eigenverbruik).
- **Bluetooth:** schakel na eerste installatie **uit** (beperkt lokaal aanvalsoppervlak; alles loopt via bedrade UTP + firmware V144+).
- **Firmware:** werk eenmalig bij naar een stabiele V144+-versie en **update daarna niet blind** (optioneel de accu in je router blokkeren van internet).

Maak daarna de lokale configuratiebestanden aan:

```bash
cp .env.example .env
cp config/config.yaml.example config/config.yaml
cp config/astrameter/config.ini.example config/astrameter/config.ini
```

Vul in `.env` in:
- `MARSTEK_HOST` (vast IP van de bedrade Marstek Venus E 3.0)
- `HOMEY_DONGLE_WS_URL` (zet eerst **Local API** aan op je Homey Energy Dongle)
- `HOMEY_BASE_URL`, `HOMEY_API_KEY` en `HOMEY_AVD_DEVICE_ID`
- `WEBHOOK_SECRET` (willekeurige sleutel — **verplicht** zodra `DRY_RUN=false`, anders fail-closed HTTP `503`)
- Laat **`DRY_RUN=true`** (Shadow Mode) voor dag 1!

Pas in `config/config.yaml` aan:
- `location` (latitude/longitude) en `pv_planes` (`kwp`, `tilt`, `azimuth` — let op: `0 = Zuid`, `-90 = Oost`, `+90 = West`)
- `homey.avd_capabilities` en optioneel `homey.insights`
- Zet `planner.ev_block_grid_charging: true` als je EV-laadpaal op een 1-fase aansluiting of gedeelde groep zonder dynamische load-balancing zit.

### 2. Hardware- & Homey-check (aanbevolen vóór live-gang)

Bouw de image éénmalig en controleer live zowel je Marstek Modbus-registers als je Homey Local API:

```bash
docker compose build p1-bridge
docker compose run --rm venuspilot python -m venuspilot.cli probe-modbus
docker compose run --rm venuspilot python -m venuspilot.cli probe-homey
```

Optioneel kun je met twee veilige korte tests (herstellen automatisch de oorspronkelijke registers) verifiëren of:
- `44003 = 0` ontladen stopt in Zelfconsumptie: `--test-neutral`
- `42000 = 0x55AA` vóór of ná `42010 = 1` geschreven moet worden: `--test-charge-order`

```bash
docker compose run --rm venuspilot python -m venuspilot.cli probe-modbus --test-neutral --test-charge-order
```

### 3. Start in Shadow Mode (Dag 1)

```bash
docker compose up -d
```

Controleer:
- `p1-bridge` health: `curl http://127.0.0.1:8081/health`
- `astrameter` dashboard: `http://<proxmox-ip>:52500`
- `venuspilot` status & 36u-widget: `http://<proxmox-ip>:8080/schedule` en `/api/status`
- Homey AVD ontvangt de 7 velden (met modus `SHADOW: ...`).

### 4. Homey Flows

1. **EV-laadpaal → VenusPilot:**
   - *ALS* laadpaal start → `POST http://<proxmox-ip>:8080/api/ev` met header `X-API-Key: <WEBHOOK_SECRET>` en JSON-body `{"charging": true}` (schakelt direct `<1s` naar `EV-PAUZE`; query-param `?token=` is bewust verwijderd om log-lekken te voorkomen).
   - *ALS* laadpaal stopt → `POST http://<proxmox-ip>:8080/api/ev` met dezelfde `X-API-Key`-header en body `{"charging": false}` (laat na 45s persistente debounce weer los).
   - *(Aanbevolen)* Vul `homey.ev_device_id` in `config/config.yaml` in zodat VenusPilot ook gemiste EV-*starts* (elke 180s) én gemiste EV-*stops* (elke 600s) zelfstandig opvangt.
2. **Pushmeldingen (Homey Pro 2023+ / Self-Hosted):**
   - VenusPilot roept `GET http://<homey-ip>/webhook?event=venuspilot_alert&tag=<bericht>` aan.
   - *ALS* Logic Webhook `venuspilot_alert` ontvangen → stuur pushmelding met tag.
3. **Homey Dashboard:**
   - Voeg een web-widget (iframe) toe met URL `http://<proxmox-ip>:8080/schedule` (alleen lokaal LAN / Tailscale; let op mixed-content bij `https://`).

### 5. Live gaan (Dag 2+)

Zet `DRY_RUN=false` in `.env` en herstart alleen `venuspilot` (`p1-bridge` en `astrameter` draaien ononderbroken door):

```bash
docker compose up -d venuspilot
```

## Lokaal ontwikkelen & testen

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
pytest -v
```
