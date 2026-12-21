# VenusPilot: praktische installatie- en configuratiehandleiding

> **Taal / Language:** [English](../installation_and_configuration.md) · **Nederlands** · [Overzicht (NL)](README.md) · [Technische documentatie (NL)](architecture_and_control.md)

Deze handleiding loodst je stap voor stap door de complete installatie van **VenusPilot**, **`p1-bridge`** en **AstraMeter** op een Docker-host (zoals een Proxmox LXC/VM, mini-pc of NAS), inclusief de inrichting van de **Marstek Venus E 3.0**, de **Homey Energy Dongle**, **Homey Pro / Self-Hosted**, de verificatie in **Shadow Mode** en het veilig live zetten.

> [!NOTE]
> **Focus op Nederland:** Deze handleiding, de standaardtarieven, de EnergyZero 15-minuten EPEX-prijzen, de DSMR P1-koppeling en alle kosten-/besparingsberekeningen zijn specifiek gericht op **Nederland**. Buiten Nederland (zoals in België of Duitsland) gelden andere belastingen, btw-regels, terugleververgoedingen, nettarieven (bijv. het Belgische capaciteitstarief), stekkerlimieten en biedzones — kosten, rendement en optimale sturing kunnen daar dus wezenlijk afwijken en vereisen aanpassingen in `config.yaml` (en mogelijk in de prijs-/meterkoppeling).

---

## 1. Vereisten en netwerkoverzicht

### Hardware en software

- **Thuisbatterij:** Marstek Venus E 3.0, **bedraad aangesloten via UTP-kabel** (Modbus TCP werkt niet betrouwbaar of helemaal niet over Wi-Fi) met firmware **V144 of hoger**.
- **Slimme meter:** DSMR 4.x / 5.x meter met een **Homey Energy Dongle** (Local API ingeschakeld).
- **Docker-host:** Linux-machine (bijv. Proxmox VM of Docker LXC, `linux/amd64` of `linux/arm64`) met Docker Engine en Docker Compose v2 (`docker compose`).
- **Smart home:** Homey Pro (Early 2023+) of Homey Self-Hosted (Homey Pro 2016–2019 wordt via een aparte webhook-instelling ook ondersteund).

### Vaste IP-adressen en netwerk (DHCP-reserveringen)

Geef alle vier de apparaten een **vast IP-adres** (DHCP-reservering in je router) en plaats de Docker-host en de Marstek in **hetzelfde L2-subnet/VLAN** (AstraMeter gebruikt UDP-broadcast discovery):

| Apparaat | Voorbeeld-IP | Poorten / verkeer | Opmerking |
| :--- | :--- | :--- | :--- |
| Homey Pro / Self-Hosted | `192.168.1.10` | TCP `80` (Local API & `/webhook`) | Ontvangt 7 AVD-velden en alerts; stuurt EV-webhooks |
| Marstek Venus E 3.0 | `192.168.1.50` | TCP `502` (Modbus), UDP (AstraMeter CT002) | Bedraad via UTP; slechts 1 Modbus TCP-client tegelijk |
| Homey Energy Dongle | `192.168.1.60` | TCP `80` (`ws://.../ws`) | 1 Hz rauwe DSMR-telegrammen |
| Docker-host (Proxmox) | `192.168.1.20` | TCP `8080` (`venuspilot`), `52500` (`astrameter`), `127.0.0.1:8081` (`p1-bridge`) | `astrameter` draait op `network_mode: host` |

> [!IMPORTANT]
> **Eén Modbus-client tegelijk:** de Marstek Venus E 3.0 accepteert doorgaans maar één actieve Modbus TCP-verbinding op poort `502`. Schakel eventuele andere Modbus-pollers (zoals Home Assistant Modbus-integraties of losse scripts) uit voordat je VenusPilot koppelt.

---

## 2. Marstek Venus E 3.0 eenmalig voorbereiden

Voer deze instellingen eenmalig uit in de **Marstek-app** voordat je containers start:

1. **Bedraad aansluiten:** verbind de Marstek met een UTP-kabel aan je netwerk en leg het IP-adres vast in je router (bijv. `192.168.1.50`).
2. **Firmware bijwerken en bevriezen:** werk de firmware eenmalig bij naar een stabiele **V144+**-versie. Zet automatische updates uit en update daarna niet blind; Marstek wijzigt Modbus-registeradressen soms tussen firmwareversies.
3. **Vermogenslimiet instellen:**
   - Zit de accu op een **gedeelde 16 A-groep** (standaard stekker): stel het maximale laad- en ontlaadvermogen in de Marstek-app hard in op **`800 W`**.
   - Alleen op een **eigen, dedicated 16 A-groep** mag hoger vermogen worden ingesteld (pas in dat geval ook `battery.max_charge_w` en `battery.max_discharge_w` in `config.yaml` aan).
4. **Sluipverbruik drukken (gratis besparing van ~€ 15–30/jaar):**
   - Zet de **off-grid / back-up poort** uit als je die niet actief gebruikt.
   - Zet **Bluetooth** uit zodra de initiële setup klaar is.
5. **Optioneel — internettoegang blokkeren:** zodra alles draait (inclusief AstraMeter CT002-koppeling) kun je de Marstek in je router blokkeren van het internet voor privacy en om ongewenste cloud-updates te voorkomen. Test daarna wel of Modbus (`:502`) en lokale NTP/tijd goed blijven werken.

---

## 3. Homey Energy Dongle voorbereiden

1. Open de **Homey-app** → ga naar je **Energy Dongle** → **Instellingen** → **Geavanceerd** → schakel **Local API** in.
2. Noteer het vaste IP-adres van de dongle (bijv. `192.168.1.60`). De WebSocket-URL is `ws://192.168.1.60/ws`.
3. Je slimme meter moet DSMR 4.x of 5.x telegrammen sturen inclusief de totaalregisters `1-0:1.7.0` (afname), `1-0:2.7.0` (teruglevering) en een geldige 4-teken CRC16-checksum achter `!`.

---

## 4. Configuratiebestanden op de Docker-host

Clone de repository op je Docker-host en kopieer de drie voorbeeldbestanden:

```bash
git clone https://github.com/gertjangj87-ops/VenusPilot.git
cd VenusPilot

cp .env.example .env
cp config/config.yaml.example config/config.yaml
cp config/astrameter/config.ini.example config/astrameter/config.ini
```

### 4.1 `.env` invullen (geheimen, IP's en Shadow Mode)

Genereer eerst een sterke willekeurige sleutel voor `WEBHOOK_SECRET`:

```bash
openssl rand -hex 32
```

Open `.env` en vul jouw lokale waarden in:

```dotenv
TZ=Europe/Amsterdam
LOG_LEVEL=INFO
CONFIG_PATH=/app/config/config.yaml
DB_PATH=/data/venuspilot.db

# Altijd starten in Shadow Mode (nul Modbus-writes naar de Marstek!)
DRY_RUN=true

# Marstek Venus E 3.0 (vast IP, bedraad)
MARSTEK_HOST=192.168.1.50
MARSTEK_PORT=502
MARSTEK_UNIT_ID=1

# Homey Energy Dongle Local API
HOMEY_DONGLE_WS_URL=ws://192.168.1.60/ws

# Interne P1-bridge (niet aanpassen voor Docker Compose)
P1_BRIDGE_URL=http://p1-bridge:8081/api/p1
P1_STALE_HTTP_MODE=503

# Homey Pro / Self-Hosted Local API (zie hoofdstuk 6 voor het opzoeken van ID's)
HOMEY_BASE_URL=http://192.168.1.10
HOMEY_API_KEY=plak_hier_je_homey_api_key
HOMEY_AVD_DEVICE_ID=plak_hier_je_avd_device_uuid

# Gedeeld geheim voor POST /api/ev en POST /api/override (via header X-API-Key)
# VERPLICHT zodra DRY_RUN=false (anders geven beide endpoints HTTP 503)
WEBHOOK_SECRET=plak_hier_de_openssl_sleutel
```

> [!TIP]
> **Precedentie:** waarden in `.env` (`DRY_RUN`, `MARSTEK_*`, `HOMEY_*`, `WEBHOOK_SECRET`, `P1_*`, `DB_PATH`, `LOG_LEVEL`) overschrijven altijd de overeenkomstige velden in `config/config.yaml`. Houd wachtwoorden en API-keys daarom uitsluitend in `.env` (staat in `.gitignore`).

### 4.2 `config/config.yaml` afstemmen op jouw huis

Loop de volgende secties in `config/config.yaml` één voor één door:

#### Locatie en zonnepanelen (`location`, `pv_planes`)

- Vul je `latitude` en `longitude` in (2 decimalen is ruim voldoende voor Open-Meteo).
- Open-Meteo gebruikt deze **azimuth-conventie**:
  - `0` = Zuid
  - `-90` = Oost
  - `+90` = West
  - `±180` = Noord
- Heb je één dakvlak op Zuid-West (`+45°`), een hellingshoek van `35°` en `4,2 kWp`:
  ```yaml
  pv_planes:
    - name: "main_roof"
      kwp: 4.2
      tilt: 35.0
      azimuth: 45.0
  ```
- Heb je een **Oost-West**-opstelling (twee dakvlakken), voeg dan simpelweg een tweede blok toe:
  ```yaml
  pv_planes:
    - name: "east_roof"
      kwp: 2.4
      tilt: 35.0
      azimuth: -90.0
    - name: "west_roof"
      kwp: 2.4
      tilt: 35.0
      azimuth: 90.0
  ```
- Heb je **geen zonnepanelen**? Zet dan `kwp: 0.0`.

#### Batterij en slijtage (`battery`)

- `nominal_capacity_kwh: 5.12` en `usable_capacity_kwh: 4.70` (over `min_soc_pct: 12.0` t/m `max_soc_pct: 100.0`) zijn afgestemd op de Marstek Venus E 3.0 op `800 W`. Pas deze alleen aan bij een ander vermogen (op 2.500 W zakt de bruikbare capaciteit naar ca. `4,2 kWh`).
- `max_charge_w: 800` en `max_discharge_w: 800` zijn apart instelbaar (stappen van `50 W`).
- `degradation_eur_per_kwh: 0.02` is de standaard slijtagekost per *ontladen* kWh (afgestemd op kalenderleeftijd van LFP bij ~200–300 cycli/jaar). Samen met `min_arbitrage_margin_eur: 0.01` geldt bovenop pure RTE-compensatie een totale buffer van `€ 0,0325/kWh` bij netladen (`€ 0,03/kWh` bij `EXPORT`). Na enkele weken kun je met `cli.py regret --days 14 --deg 0.03` of `--deg 0.06` toetsen of een strengere drempel op jouw data beter werkt.

#### Tarieven 2027 (`tariff`)

Standaard ingesteld op Zonneplan 2027 zonder saldering:

```yaml
tariff:
  vat_rate: 0.21
  buy_markup_eur_kwh: 0.0200    # Inkoopvergoeding incl. btw
  energy_tax_eur_kwh: 0.1065    # Energiebelasting incl. btw (check definitieve 2027-waarde in januari!)
  sell_bonus_eur_kwh: 0.0200    # Terugleververgoeding bovenop kale EPEX
```

Gebruik je een andere Nederlandse dynamische leverancier (bijv. Tibber, ANWB, Frank Energie), pas dan `buy_markup_eur_kwh` en `sell_bonus_eur_kwh` aan op hun actuele voorwaarden (alle bedragen in `buy_markup` en `energy_tax` zijn **inclusief btw**). Let buiten Nederland op dat de standaard EPEX-bron de Nederlandse biedzone (EnergyZero NL) opvraagt en dat de LP geen buitenlandse heffingen zoals het Belgische capaciteitstarief of Duitse EEG-vergoedingen modelleert.

#### Planner en EV-veiligheid (`planner`)

- **`ev_block_grid_charging` (belangrijke veiligheidsvraag!):**
  - `false` (standaard): tijdens een goedkope EV-laadnacht mag de thuisbatterij op `800 W` (~3,5 A) meeladen uit het net, terwijl ontladen naar de auto geblokkeerd blijft (`EV_PAUSE`). Geschikt bij een **3-fasenaansluiting** of laadpaal met **dynamische load-balancing**.
  - `true`: zodra de auto laadt wordt ook netladen van de thuisbatterij geblokkeerd (`EV_PAUSE`). **Zet dit op `true` bij een 1-fase aansluiting of gedeelde groep zonder dynamische load-balancing** om overbelasting van de hoofdzekering te voorkomen.
- Laat `min_arbitrage_margin_eur: 0.01`, `allow_grid_export_arbitrage: true`, `mode_hysteresis_eur: 0.015`, `min_charge_block_quarters: 2`, `ev_release_debounce_s: 45` en `ev_max_pause_hours: 12.0` eerst op de standaardwaarden staan. (Zet `allow_grid_export_arbitrage: false` als je nooit actief wilt terugleveren via Force Discharge `EXPORT`.)

#### Vijf dagdelen (`calibration.load_profile_blocks`)

De 5 standaardblokken (`night`, `morning`, `afternoon`, `evening_peak`, `late_evening`) sluiten aan op een regulier Nederlands ritme (`00–07`, `07–12`, `12–17`, `17–21`, `21–24`) en worden dagelijks gekalibreerd met recentheidsgewogen `P25`/`P50`/`P75`-kwantielen (`load_profile_recency_half_life_days: 5.0`, Tukey trimean voor LP-last, `P75` voor Pass 2 PV-unmasking). Je kunt de uren en `default_w`/`min_w`/`max_w` aanpassen zolang de blokken zonder gaten of overlap exact `[0, 24)` dekken.

#### Homey en optionele sensoren (`homey`)

- `homey_power_invert_sign`: standaard `false` (`+` = laden, `-` = ontladen). Zet op `true` als je wilt dat het Homey AVD `+` toont bij ontladen en `-` bij laden (handig voor Homey Energy).
- **Sterk aanbevolen:** vul `homey.ev_device_id` (en `ev_power_capability: "measure_power"`) in als je een EV-laadpaal in Homey hebt. Dan pollt VenusPilot de laadpaal ook als vangnet (elke `180 s` in rust, elke `600 s` tijdens `EV_PAUSE`) voor het geval een webhook tijdens een Homey-herstart verloren gaat.
- **Optioneel maar nuttig voor `pv_factor`:** vul `homey.insights.grid_power_uri`/`grid_power_id` (slimme meter), `pv_power_uri`/`pv_power_id` (omvormer 7d Insights) en/of `pv_live_device_id` (omvormer live vermogen in Watt) in. Hoe je deze ID's vindt staat in [hoofdstuk 6](#6-homey-pro--self-hosted-volledig-inrichten).

### 4.3 `config/astrameter/config.ini` controleren

De standaard `config/astrameter/config.ini` werkt direct samen met `p1-bridge`:

```ini
[GENERAL]
DEVICE_TYPE = ct002
THROTTLE_INTERVAL = 0
DASHBOARD_ALLOW_WRITE = False

[JSON_HTTP]
URL = http://127.0.0.1:8081/api/p1
JSON_PATHS = $.power_w
```

- `DEVICE_TYPE = ct002` wordt aanbevolen voor de Marstek Venus E 3.0 (alternatief: `shellypro3em`).
- `DASHBOARD_ALLOW_WRITE = False` voorkomt dat iemand op je LAN zonder authenticatie de configuratie op poort `:52500` kan wijzigen.
- **Tip:** zodra AstraMeter naar wens draait, pin de Docker-image in `docker-compose.yml` op een vaste tag of digest in plaats van `:latest`.

---

## 5. Image bouwen en live verbindingstests (vóór opstarten)

Bouw eerst de gedeelde `venuspilot:local` Docker-image (dit duurt een paar minuten omdat SciPy en NumPy worden geïnstalleerd uit `requirements.lock` met hash-verificatie):

```bash
docker compose build p1-bridge
```

> [!NOTE]
> In `docker-compose.yml` definieert alleen `p1-bridge` de `build: .`-stap met `image: venuspilot:local`, en hergebruikt `venuspilot` diezelfde image. Draai daarom altijd eerst `docker compose build p1-bridge` voordat je `docker compose run --rm venuspilot ...` uitvoert.

### 5.1 Modbus TCP testen (`probe-modbus`)

Begin met een volledig **read-only** controle op de Marstek:

```bash
docker compose run --rm venuspilot python -m venuspilot.cli probe-modbus
```

Controleer in de uitvoer drie concrete zaken:
1. **Verbinding & SoC:** komen `32100 Battery Voltage` (~50–54 V), `32104 SoC` en `32200 AC Voltage` (~230 V) logisch door?
2. **Teken van `32202-32203 AC Power`:** terwijl de accu **laadt** moet dit getal **positief (`+`)** zijn en tijdens **ontladen negatief (`-`)**. Is het bij jouw firmware precies omgekeerd, zet dan `modbus.ac_power_invert_sign: true` in `config/config.yaml`.
3. **Schaal van `33000-33003`:** vergelijk `x0.01` en `x0.1` met het totaal geladen/ontladen kWh in de Marstek-app (standaard `0.01` kWh/eenheid).

Draai daarna de twee korte live-tests (de CLI zet alle oorspronkelijke registers na afloop automatisch terug):

```bash
docker compose run --rm venuspilot python -m venuspilot.cli probe-modbus --test-neutral --test-charge-order
```

- **Uitkomst `--test-neutral`:**
  - `RESULT: OK -> use neutral_strategy: max_discharge_zero` → laat de standaard `neutral_strategy: "max_discharge_zero"` staan (beste gedrag: blokkeert ontladen maar vangt onverwacht PV-overschot op).
  - `RESULT: 44003=0 appears ignored` → zet `modbus.neutral_strategy: "force_standby"` in `config/config.yaml`.
- **Uitkomst `--test-charge-order`:**
  - `Test A passed` → laat `modbus.enable_rs485_before_force_mode: true` staan.
  - `Test B passed` → zet `modbus.enable_rs485_before_force_mode: false` in `config/config.yaml`.

### 5.2 Eenmalige live planning testen (`plan-once`)

Test of EnergyZero (15-minuten EPEX) en Open-Meteo (GTI) bereikbaar zijn en een zinnig schema opleveren:

```bash
docker compose run --rm venuspilot python -m venuspilot.cli plan-once --soc 50
```

Je ziet direct het aantal gevonden kwartieren, `tomorrow=True/False`, `v_end` en de eerste 32 geplande kwartieren met stand en reden.

### 5.3 Homey Local API testen (`probe-homey`)

Zodra je Homey API Key en AVD hebt aangemaakt (zie hoofdstuk 6), test je de koppeling read-only:

```bash
docker compose run --rm venuspilot python -m venuspilot.cli probe-homey
```

Alle 7 AVD-capabilities moeten `[OK]` melden (en eventuele Insights-logs het aantal gevonden kwartieren).

---

## 6. Homey Pro / Self-Hosted volledig inrichten

### 6.1 Homey Local API Key aanmaken

1. Open de **Homey Web App** (`https://my.homey.app`) → **Instellingen** (tandwiel) → **API Keys** → **Nieuwe API Key**.
2. Geef de sleutel een naam (bijv. `VenusPilot`) en geef rechten voor **Devices (lezen & bedienen)** en **Insights (lezen)** (als je Insights gebruikt).
3. Kopieer de sleutel direct naar `HOMEY_API_KEY` in `.env`.

### 6.2 Advanced Virtual Device (AVD) met 7 velden aanmaken

1. Installeer de community-app **Device Capabilities** uit de Homey App Store.
2. Voeg een nieuw apparaat toe → **Device Capabilities** → **Advanced Virtual Device** (noem het bijv. `VenusPilot Accu`).
3. Maak in de apparaatinstellingen deze **7 velden** aan en zorg dat de **Capability ID's** overeenkomen met `homey.avd_capabilities` in `config/config.yaml`:

| # | Weergavenaam (voorbeeld) | Veldtype in Device Capabilities | Standaard Capability ID (`config.yaml`) | Eenheid | Toelichting |
| :---: | :--- | :--- | :--- | :--- | :--- |
| 1 | Batterij SoC | Batterij / Nummer | `measure_battery` | `%` | Gefilterde SoC (`0–100`) |
| 2 | Batterijvermogen | Vermogen / Nummer | `measure_power` | `W` | `+` laden / `-` ontladen (omkeerbaar via `homey_power_invert_sign`) |
| 3 | Modus | Tekst | `string_mode` | — | Bijv. `DISCHARGE`, `HOLD`, `CHARGE`, `EV_PAUSE` (of `SHADOW: ...`) |
| 4 | Sluipverbruik (nacht) | Nummer | `number_base_load` | `W` | Gekalibreerde `night`-blok waarde |
| 5 | PV-factor | Nummer | `number_pv_factor` | — | Fysieke PV-correctiefactor (`0.50–1.30`) |
| 6 | Gemeten RTE | Nummer | `number_rte` | `%` | Round-trip efficiency (`74.0–86.0`) |
| 7 | Besparing vandaag | Nummer | `number_savings_today` | `€` | Bruto besparing vandaag tot nu toe |

> [!TIP]
> **Exacte Device UUID en Capability ID's opzoeken:** open [Homey Developer Tools](https://tools.developer.homey.app/tools/devices), zoek je nieuwe AVD op, kopieer de `id` (UUID) naar `HOMEY_AVD_DEVICE_ID` in `.env`, en controleer onder `capabilitiesObj` de exacte keys (Device Capabilities genereert soms ID's zoals `measure_number.base_load` — neem de exacte key over in `config/config.yaml` onder `homey.avd_capabilities`!). Op dezelfde manier vind je daar de UUID van je EV-laadpaal (`ev_device_id`), je PV-omvormer (`pv_live_device_id`) en onder **Tools → Insights** de exacte URI (`homey:device:<uuid>`) en log-ID (`measure_power`) voor `homey.insights`.

### 6.3 Homey Flows aanmaken

#### Flow 1 — EV-laadpaal naar VenusPilot (`POST /api/ev`)

Maak een Advanced Flow (of twee gewone Flows) met de Logic-kaart **Maak een webverzoek** (*Make a web request*):

- **Wanneer EV-laadpaal start met laden** *(bijv. laadstatus wordt actief of vermogen > 500 W)*:
  - **Methode:** `POST`
  - **URL:** `http://<docker-host-ip>:8080/api/ev`
  - **Headers:**
    ```text
    Content-Type: application/json
    X-API-Key: <jouw WEBHOOK_SECRET uit .env>
    ```
  - **Body:**
    ```json
    {"charging": true}
    ```
  - *Effect:* VenusPilot schakelt binnen `< 1 s` naar `EV_PAUSE`.

- **Wanneer EV-laadpaal stopt met laden:**
  - **Methode:** `POST`
  - **URL:** `http://<docker-host-ip>:8080/api/ev`
  - **Headers:** zelfde `Content-Type` en `X-API-Key` header.
  - **Body:**
    ```json
    {"charging": false}
    ```
  - *Effect:* na `45 s` debounce (overleeft herstarts) hervat VenusPilot het normale plan.

> [!CAUTION]
> Gebruik altijd de HTTP-header **`X-API-Key`**. Query-parameters zoals `?token=...` worden bewust geweigerd met HTTP `401` zodat het geheim nooit in logs of browserhistorie lekt.

#### Flow 2 — Pushmeldingen bij storingen (`venuspilot_alert`)

VenusPilot stuurt bij storingen (Modbus offline > 180 s, drift circuit breaker open, P1 stale > 60 s, lege EPEX-cache, 12 u EV-timeout) automatisch een `GET`-verzoek naar:

```text
http://<homey-ip>/webhook?event=venuspilot_alert&tag=<bericht>
```

Maak hiervoor 1 simpele Flow in Homey:
- **ALS:** Logica → **Webhook `venuspilot_alert` is ontvangen**
- **DAN:** Tijdlijn / Pushmelding → stuur melding met de lokale tag **`Tag`** (bevat de exacte melding van VenusPilot).

*(Gebruik je nog een oudere Homey Pro 2016–2019? Zet dan `HOMEY_WEBHOOK_PATH=/api/manager/logic/webhook/{event}` in `.env`.)*

#### Flow / Widget 3 — Homey Dashboard 36-uurs schema (`/schedule`)

1. Open je **Homey Dashboard** → voeg een **Web-widget** (iframe) toe.
2. URL: `http://<docker-host-ip>:8080/schedule`.
3. De widget ververst zichzelf elke 60 s in één request en toont prijsbalken, verwachte SoC-lijn, 5-dagdelenprofiel, balans-status en actieve waarschuwingsbadges.
4. *Netwerknoot:* dit is een lokale HTTP-URL en werkt op je thuisnetwerk (LAN) of via Tailscale/VPN. Open je het Homey Dashboard via `https://`, dan kunnen browsers een `http://`-iframe blokkeren (*mixed content*); gebruik in dat geval een lokale reverse proxy met HTTPS of bekijk `/schedule` direct op LAN/Tailscale.

---

## 7. Starten, AstraMeter koppelen en Shadow Mode verifiëren

### 7.1 Containers starten

Zorg dat `DRY_RUN=true` in `.env` staat en start alle drie de containers:

```bash
docker compose up -d
docker compose ps
```

Controleer de status van elke schakel:

```bash
# 1. p1-bridge (op de Docker-host zelf; 127.0.0.1 is bewust alleen lokaal)
curl -s http://127.0.0.1:8081/health
curl -s http://127.0.0.1:8081/api/p1

# 2. VenusPilot health & status
curl -s http://127.0.0.1:8080/health
curl -s http://127.0.0.1:8080/api/status
```

- Open `http://<docker-host-ip>:52500` in je browser: je ziet het **AstraMeter**-dashboard met actuele wattages uit `p1-bridge` (en read-only vanwege `DASHBOARD_ALLOW_WRITE = False`).
- Open `http://<docker-host-ip>:8080/schedule`: je ziet de badge `SHADOW MODE` en het 36-uurs plan.
- Open `http://<docker-host-ip>:8080/docs`: interactieve Swagger UI om alle endpoints te bekijken en te testen (klik op **Authorize** en vul je `WEBHOOK_SECRET` in voor `GET /api/logs`, `POST /api/ev` en `POST /api/override`).

### 7.2 Virtuele CT002 koppelen in de Marstek-app

1. Open de **Marstek-app** → kies je Venus E 3.0 → **Slimme meter / CT toevoegen** → kies **CT002** (of Shelly Pro 3EM als je dat koos in `config.ini`).
2. De Marstek vindt de virtuele meter van AstraMeter automatisch over UDP.
3. Zet de werkmodus van de Marstek op **Zelfconsumptie (Self-Consumption / Anti-feed)**.
4. Test met een waterkoker (~2.000 W): binnen `~0,6–1,0 s` moet de Marstek opschalen naar `800 W` ontladen (of bij zonoverschot direct gaan laden).

### 7.3 Verifieer `P1_STALE_HTTP_MODE` (belangrijke veiligheidstest)

Trek tijdens Shadow Mode de Homey Energy Dongle 30 seconden los (of herstart hem):
1. Na `15 s` geeft `p1-bridge` HTTP `503` op `/api/p1` en logt een `STALE`-waarschuwing.
2. Kijk op AstraMeter (`:52500`) en de Marstek:
   - Stopt AstraMeter met het uitsturen van het laatste bevroren wattage (Marstek gaat naar ~0 W)? → Laat `P1_STALE_HTTP_MODE=503` staan.
   - Blijft AstraMeter bij `503` de oude waarde herhalen? → Zet `P1_STALE_HTTP_MODE=zero` in `.env` en herstart alleen `p1-bridge` (`docker compose up -d p1-bridge`).
3. Na `60 s` ontvang je op Homey een pushmelding (`P1 bridge stale`) en zodra de dongle terug is een herstelmelding.

### 7.4 Acceptatie-checklist Shadow Mode (minimaal 48 uur, ideaal 7–14 dagen)

Bekijk de logs met `docker compose logs -f venuspilot` en vink alle punten af voordat je live gaat:

- [ ] **EPEX-validatie:** logs tonen `96` kwartieren per normale dag (geen onverklaarbare waarschuwingen).
- [ ] **13:05 CET horizon-sprong:** rond 13:05–13:15 verschijnt `=== HORIZON-JUMP SNAPSHOT (tomorrow prices available) ===` met `BEFORE` (~44q) en `AFTER` (~140q), zonder rare sprongen.
- [ ] **Schone Modbus-logs:** `[SHADOW MODE]` logt alleen bij een echte modus- of parameterwissel (geen spam elke 30 s) en `modbus_writes == 0`.
- [ ] **EV-flow getest:** laadpaal starten geeft binnen 1 s `EV_PAUSE`; stoppen laat netjes na `45 s` los.
- [ ] **Homey AVD:** alle 7 velden worden elke minuut bijgewerkt (modus toont `SHADOW: ...`), geen `0%` SoC-dip bij herstart.
- [ ] **Nachtelijke taken (dag 2+):** om `03:10` (Insights sync), `03:15` (kalibratie + `daily_summary`) en `03:20` (SQLite-backup in `/data/backups/`) draaien zonder fouten.
- [ ] **Rapport & regret bekeken:** draai na enkele dagen `cli.py report --days 7` en `cli.py regret --days 7` om te zien of de gesimuleerde standen en het 5-dagdelenprofiel logisch aansluiten op jouw verbruik.

---

## 8. Live gaan (`DRY_RUN=false`) en dagelijks beheer

### 8.1 Overschakelen naar live aansturing

1. Controleer nog één keer dat `WEBHOOK_SECRET` in `.env` gevuld is (niet leeg — in live mode weigeren `/api/ev` en `/api/override` anders met HTTP `503`).
2. Wijzig in `.env`:
   ```dotenv
   DRY_RUN=false
   ```
3. Herstart **alleen** `venuspilot` (`p1-bridge` en `astrameter` draaien ongestoord door):
   ```bash
   docker compose up -d venuspilot
   docker compose logs -f venuspilot
   ```
4. Controleer dat de eerste Modbus-schakeling direct slaagt met read-back verificatie en dat de `SHADOW MODE`-badge op `/schedule` verdwijnt.

### 8.2 Handmatige override (`POST /api/override`)

Wil je tijdelijk handmatig ingrijpen (bijv. 2 uur geforceerd laden vóór een storm of vasthouden), gebruik dan `POST /api/override` met je `X-API-Key`:

```bash
# 2 uur geforceerd laden op 800 W tot 95% SoC
curl -X POST http://<docker-host-ip>:8080/api/override \
  -H "Content-Type: application/json" \
  -H "X-API-Key: <WEBHOOK_SECRET>" \
  -d '{"mode": "CHARGE", "duration_minutes": 120, "charge_power_w": 800, "target_soc_pct": 95}'

# Tijdelijk vasthouden (HOLD) voor 60 minuten
curl -X POST http://<docker-host-ip>:8080/api/override \
  -H "Content-Type: application/json" \
  -H "X-API-Key: <WEBHOOK_SECRET>" \
  -d '{"mode": "HOLD", "duration_minutes": 60}'

# Direct terug naar automatische LP-planning
curl -X POST http://<docker-host-ip>:8080/api/override \
  -H "Content-Type: application/json" \
  -H "X-API-Key: <WEBHOOK_SECRET>" \
  -d '{"mode": "AUTO"}'
```

- Tijdens een actieve EV-laadsessie met `ev_block_grid_charging: true` weigert `mode: "CHARGE"` met HTTP `409 Conflict` (beveiliging voor je hoofdzekering). Voeg alleen `"force": true` toe als je zeker weet dat je aansluiting dat aankan.
- `mode: "EV_PAUSE"` en `mode: "CHARGE"` met `charge_power_w: 0` worden geweigerd met HTTP `422`.

### 8.3 Rapportage, regret-analyse en updates

```bash
# Recente waarschuwingen, fouten en mijlpaal-events opvragen via de HTTP-API (met secret-masking)
curl -s -H "X-API-Key: <WEBHOOK_SECRET>" "http://<docker-host-ip>:8080/api/logs?source=all&level=INFO&limit=50"

# Weekrapportage (bruto/netto besparing, Modbus-writes, BMS-glitches, P1-stale, kalibratie)
docker compose run --rm venuspilot python -m venuspilot.cli report --days 7

# Offline regret-analyse (vergelijkt jouw echte data met dom 24/7 en perfect-foresight LP-orakel)
docker compose run --rm venuspilot python -m venuspilot.cli regret --days 14
docker compose run --rm venuspilot python -m venuspilot.cli regret --days 14 --deg 0.03

# Bijwerken na git pull (herbouwt de gedeelde image en herstart zonder dataverlies)
git pull
docker compose build p1-bridge
docker compose up -d
```

### 8.4 Backups en herstellen (restore)

VenusPilot maakt elke nacht om `03:20` automatisch een consistente SQLite-backup in het Docker-volume onder `/data/backups/venuspilot-YYYY-MM-DD.db` (standaard 7 dagen bewaard).

**Backup bekijken of naar je host kopiëren:**

```bash
docker compose exec venuspilot ls -lh /data/backups/
docker compose cp venuspilot:/data/backups/venuspilot-2027-01-15.db ./venuspilot-backup.db
```

**Terugzetten van een backup (veilige WAL-procedure):**

```bash
# 1. Stop venuspilot (p1-bridge en astrameter blijven doorlopen!)
docker compose stop venuspilot

# 2. Vervang venuspilot.db én verwijder oude -wal/-shm bestanden atomair
docker compose run --rm venuspilot sh -c \
  'rm -f /data/venuspilot.db-wal /data/venuspilot.db-shm && cp /data/backups/venuspilot-2027-01-15.db /data/venuspilot.db'

# 3. Start venuspilot opnieuw
docker compose up -d venuspilot
```

---

## 9. Veelvoorkomende problemen (troubleshooting)

| Symptoom | Waarschijnlijke oorzaak | Oplossing |
| :--- | :--- | :--- |
| **`POST /api/ev` of `/api/override` geeft HTTP `503`** | `DRY_RUN=false`, maar `WEBHOOK_SECRET` is leeg in `.env`. | Vul een willekeurige `WEBHOOK_SECRET` in `.env` en herstart `venuspilot`. |
| **`POST /api/ev` geeft HTTP `401`** | Verkeerde sleutel, ontbrekende `X-API-Key`-header, of nog `?token=` in de URL gebruikt. | Stuur de sleutel uitsluitend via header `X-API-Key: <secret>`. |
| **`POST /api/override` geeft HTTP `409 Conflict`** | `mode: "CHARGE"` aangevraagd terwijl `ev_charging == true` én `ev_block_grid_charging == true`. | Wacht tot de EV stopt, of stuur bewust `"force": true` mee als je hoofdzekering het toelaat. |
| **Marstek vindt virtuele CT002 niet** | `astrameter` draait niet op `network_mode: host`, of Marstek zit op een ander VLAN/subnet (geen UDP-broadcast). | Verifieer `network_mode: host` in `docker-compose.yml`, zet beide op hetzelfde L2-subnet en controleer host-firewall (UDP). |
| **`probe-modbus` geeft timeout / connection refused** | Verkeerd IP, Wi-Fi i.p.v. UTP, firmware `< V144`, of andere Modbus-client bezet de enige TCP-socket. | Sluit bedraad aan, update naar V144+, stop andere Modbus-pollers (bijv. HA) en herstart eventueel de Marstek. |
| **`44003 = 0` stopt ontladen niet bij `--test-neutral`** | Specifieke Marstek-firmware negeert `44003` in Self-Consumption. | Zet `modbus.neutral_strategy: "force_standby"` in `config/config.yaml`. |
| **Laad-/ontlaadteken omgekeerd in logs of Homey** | Firmware rapporteert `32202-32203` met omgekeerd teken, of Homey Energy verwacht `+` = ontladen. | Gebruik `modbus.ac_power_invert_sign: true` als `probe-modbus` het teken verkeerd toont; gebruik `homey.homey_power_invert_sign: true` alleen voor weergave in Homey. |
| **Badge `Modbus Circuit Breaker OPEN`** | 3 opeenvolgende read-backs op hetzelfde commando zijn mislukt (bijv. BMS-beveiliging of firmware-fout). | Controleer `docker compose logs venuspilot` en de Marstek-app. De breaker probeert na 60 min automatisch opnieuw, of direct na een nieuw commando / `POST /api/override`. |
| **`p1-bridge` blijft `stale` (`HTTP 503`)** | Local API staat uit op de Homey Energy Dongle, verkeerd IP, of meter levert geen `1-0:1.7.0`/`2.7.0` of geldige CRC16. | Controleer `docker compose logs p1-bridge` en de Local API-schakelaar in de Homey-app. |
| **`probe-homey` meldt `MISSING on AVD!`** | De Capability ID in Homey Device Capabilities wijkt af van de naam in `config.yaml`. | Zoek de exacte keys op in `tools.developer.homey.app` en pas `homey.avd_capabilities` aan. |
| **Homey Dashboard toont leeg iframe bij `/schedule`** | Mixed content (`https://` dashboard laadt `http://` LAN-iframe) of gebruiker zit niet op LAN/Tailscale. | Open via LAN/Tailscale of plaats een lokale HTTPS reverse proxy vóór poort `8080`. |
