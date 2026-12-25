# VenusPilot — Installatie & Configuratie

> **Taal / Language:** [English](../installation_and_configuration.md) · **Nederlands** · [Overzicht (NL)](README.md) · [Architectuur (NL)](architecture_and_control.md)

Deze handleiding helpt je om VenusPilot op **elke Linux Docker-host** (Raspberry Pi, NAS, Linux VM, mini-pc of Proxmox) te installeren — van adapterkeuze en verbindingstests tot Shadow Mode en dagelijks beheer.

> [!NOTE]
> **Regionale standaardwaarden:** De voorbeeldtarieven en prijsbron zijn gericht op **Nederland** (`energyzero_nl`, 2027 dynamisch tarief zonder saldering). Buiten Nederland pas je `location` en `prices.tariff` aan en kies of bouw je passende adapters onder [`src/venuspilot/adapters/`](../../src/venuspilot/adapters/README.md).

---

## 1. Kies je opstelling (Adapters & Compose-profielen)

VenusPilot draait als één kerncontainer (`venuspilot`) met optionele 1-seconde sidecars die je kiest via `COMPOSE_PROFILES` in `.env`:

| Onderdeel | Standaard (referentie-opstelling) | Ingebouwde alternatieven |
| :--- | :--- | :--- |
| **Thuisbatterij** (`battery.type`) | `marstek_venus_e3` (Modbus TCP `:502`) | `simulator` (virtuele accu om lokaal zonder hardware te testen) |
| **1-seconde meter** (`COMPOSE_PROFILES`) | `p1-bridge,astrameter` (DSMR P1 + virtuele CT002/Shelly) | `p1-bridge,uni-meter`, `p1-bridge` (fysieke CT-klem), of *(leeg)* |
| **Prijzen & tarief** (`prices.type`) | `energyzero_nl` (`nl_dynamic_2027`) | Tariefmodellen: `nl_dynamic_2027`, `fixed`, `passthrough` |
| **Zonvoorspelling** (`solar.type`) | `open_meteo` (gratis, meerdere dakvlakken) | `none` (geen zonnepanelen — nul API-calls) |
| **Slimme meter** (`meter.type`) | `p1_bridge_http` | Zie [adapters/meters/](../../src/venuspilot/adapters/meters/README.md) |
| **Dashboards & domotica** | Ingebouwd `/live` & `/schedule` + Pure REST API (`/api/*`) | Losse Homey SDK 3-app, Home Assistant REST, Node-RED |

---

## 2. Voorbereiding & Hardware

1. **Docker-host:** Een Linux-machine op je lokale netwerk met Docker Engine + Docker Compose v2 (`docker compose version`) en werkende NTP-tijdsynchronisatie.
2. **Vaste lokale IP-adressen (DHCP-reservering):** Geef je Docker-host, batterij, slimme-meterdongle en (indien gebruikt) domotica-hub een vast IP in je router.
3. **Batterij voorbereiden (referentie: Marstek Venus E 3.0):**
   - Sluit bekabeld aan via UTP en controleer firmware `V144+` (update daarna niet blind).
   - Stel de **harde vermogenslimiet** in de officiële app in (bijv. `800 W` op een gedeelde groep).
   - **NL 800 W-praktijk & waarschuwing Marstek app-limiet:** De 800 W-norm op een gedeelde 16 A-eindgroep draait om **ontladen/terugleveren** (stroom die de groep extra belast buiten de 16 A-automaat om). Asymmetrisch netladen (bijv. `max_charge_w: 1200`, `max_discharge_w: 800`) loopt elektrisch gewoon via de automaat — **maar let op:** als de officiële Marstek-app maar één gecombineerde hardwarelimiet (`800 W` vs. `2500 W`) kent, vervalt bij het verhogen naar `2500 W` de hardwarematige 800 W-ontlaadbegrenzing in de accu zelf! Verhoog de app-limiet daarom alleen op een eigen 16 A-groep, of wees je bewust dat ontlaadbegrenzing dan afhangt van de virtuele/CT-meter + VenusPilot.
   - Optionele gratis winst: zet de off-grid/back-up poort en Bluetooth uit in de app om het sluipverbruik te verlagen (~8 W i.p.v. ~18 W).
4. **Slimme meter (referentie: DSMR P1-dongle):** Zorg dat je P1-dongle een lokale DSMR-stroom aanbiedt (bijv. Local API ingeschakeld op een Homey Energy Dongle).

---

## 3. Downloaden & Configureren

```bash
git clone https://github.com/gertjangj87-ops/VenusPilot.git
cd VenusPilot

cp .env.example .env
cp config/config.yaml.example config/config.yaml
cp config/astrameter/config.ini.example config/astrameter/config.ini  # alleen bij AstraMeter
```

### 3.1 `.env` invullen (inloggegevens, IP's & profielen)

**Voorrangscontract:** `config/config.yaml` bevat alle functionele instellingen (locatie, batterijlimieten, tarieven, dakvlakken, planner, kalibratie); `.env` bevat omgevingsvariabelen, secrets en host-overrides. Elke niet-lege variabele in `.env` wint van `config.yaml`. Een **lege** `MARSTEK_HOST=` zet VenusPilot expliciet in **pre-hardware standby** (nul batterij-polls).

Belangrijkste instellingen in `.env`:

- `COMPOSE_PROFILES`:
  - `p1-bridge,astrameter` *(standaard — virtuele CT002/Shelly over UDP)*
  - `p1-bridge,uni-meter` *(alternatieve virtuele meter — zie [deploy/realtime_meter/uni-meter/](../../deploy/realtime_meter/uni-meter/README.md))*
  - `p1-bridge` *(pre-hardware standby, of fysieke CT-klem voor de 1s-lus)*
  - *(leeg)* *(alleen `venuspilot`)*
- `DRY_RUN=true` — **start altijd in Shadow Mode** (strikte boolean: `true`/`false`; typfouten stoppen direct bij opstarten).
- `MARSTEK_HOST=` — het vaste LAN-IP van je accu (bijv. `192.168.1.50`), of leeg laten voor pre-hardware standby.
- `P1_DONGLE_WS_URL=ws://<dongle-ip>/ws` — exact WebSocket-adres van je DSMR P1-dongle (bijv. `ws://192.168.1.171/ws`; het oudere `HOMEY_DONGLE_WS_URL` blijft als fallback werken).
- `WEBHOOK_SECRET` — maak een willekeurig geheim (`openssl rand -hex 24`). Verplicht vóórdat je naar `DRY_RUN=false` gaat (beveiligde endpoints blokkeren fail-closed met HTTP `503` als dit leeg is).

### 3.2 `config/config.yaml` controleren

Loop de modulaire secties in `config/config.yaml` langs:

- **`location`:** Je breedtegraad, lengtegraad en tijdzone (`Europe/Amsterdam`).
- **`battery`:** Kies `type` (`marstek_venus_e3` of `simulator`), controleer `usable_capacity_kwh`, `max_charge_w`, `max_discharge_w` en `degradation_eur_per_kwh` (standaard `0.02` €/kWh ontladen).
- **`prices`:** Kies `type` (`energyzero_nl`) en controleer de tariefconstanten onder `tariff` (`vat_rate`, `buy_markup_eur_kwh`, `energy_tax_eur_kwh`, `sell_bonus_eur_kwh`) voor jouw leverancier.
- **`solar`:** Gebruik `type: "open_meteo"` met één of meer dakvlakken (`kwp`, `tilt`, `azimuth` waarbij `0` = Zuid, `-90` = Oost, `+90` = West) — of zet `type: "none"` als je geen zonnepanelen hebt.
- **`planner`:**
  - `ev_block_grid_charging`: standaard `false` laat de accu meeladen tijdens goedkope EV-nachten (prima bij 3-fasen of dynamische load-balancing). **Zet op `true` bij een 1-fase aansluiting of gedeelde groep zonder dynamische load-balancing.**
  - `allow_grid_export_arbitrage`: standaard `true` schakelt `EXPORT` in op echt lucratieve spreads (zet `false` om alleen voor eigen huisverbruik te draaien).
- **`calibration.load_profile_blocks`:** Vijf aaneengesloten dagdelen over `[0, 24)`. Alleenstaanden met laag nachtverbruik (~100 W) verlagen `min_w` van het `night`-blok best van `200` naar `80`.

> **Upgraden vanaf een oudere platte `config.yaml`?** De oude secties (`modbus:`, `tariff:`, `pv_planes:`, `p1_bridge:`) blijven automatisch volledig ondersteund.

### 3.3 Pre-hardware standby & testen zonder fysieke accu

Je kunt VenusPilot al **vóór** levering van je accu draaien om echte P1-data te verzamelen, je huisverbruik te kalibreren en het 36-uurs schema te bekijken:
- **Pre-hardware standby (aanbevolen vóór levering):** Zet `COMPOSE_PROFILES=p1-bridge` en laat `MARSTEK_HOST=` leeg in `.env`. VenusPilot leest je P1-meter uit, kalibreert je verbruik en serveert `/live` en `/schedule` zonder batterij-fouten of outage-alarmen.
- **Virtuele accu-simulatie:** Zet `BATTERY_TYPE=simulator` in `.env` om lokaal met een in-memory virtuele accu te testen.

---

## 4. Bouwen & Verbindingstests

Bouw de gedeelde Docker-image eenmalig:

```bash
docker compose build venuspilot
```

Controleer daarna je adapters en hardware vóórdat je de 24/7-lus start:

```bash
# 1. Bekijk alle geregistreerde adapters
docker compose run --rm venuspilot python -m venuspilot.cli list-adapters

# 2. Test batterijverbinding en firmwaregedrag (toont zowel Gen 3 34002 x0,1% als legacy 32104 SoC)
docker compose run --rm venuspilot python -m venuspilot.cli probe-battery
docker compose run --rm venuspilot python -m venuspilot.cli probe-battery --test-neutral --test-charge-order

# 3. Draai een eenmalig 36-uurs plan op live prijzen en zonvoorspelling
docker compose run --rm venuspilot python -m venuspilot.cli plan-once --soc 50 --use-db --all
```

> **Waarom `plan-once` kan afwijken van `/schedule`:** Zonder `--use-db` gebruikt `plan-once` standaard startkalibratie zonder SQLite-balanshistorie (waardoor soft-balance niet triggert). Daarnaast werkt `mode_hysteresis_eur` alleen op het actieve kwartier (`t = 0`) t.o.v. de live vorige stand.

---

## 5. Controleren in Shadow Mode → Live gaan

Start de stack in Shadow Mode (`DRY_RUN=true` in `.env`):

```bash
docker compose up -d
docker compose ps
docker compose logs -f venuspilot
```

Controleer deze vijf punten gedurende **24–48 uur** voordat je live schakelt:

1. **Gezondheid & status:** `curl http://<host-ip>:8080/health` geeft HTTP `200` (`status: ok`) en `/api/status` toont logische batterij-SoC, vermogen en verse meterdata.
2. **Dashboards:** Open `http://<host-ip>:8080/live` (realtime energiestroom, 10m-grafiek & kalibratie) en `http://<host-ip>:8080/schedule` (36u-schema) in je browser — beide tonen de badge `SHADOW MODE` netjes.
3. **1-seconde nul-op-de-meter:** Zet een waterkoker (~2 kW) aan en controleer dat de batterij (via fysieke CT of AstraMeter/`uni-meter`) binnen ~1 seconde bijregelt.
4. **Beslissingen in Shadow Mode:** Kijk rond `13:05–13:15` (wanneer de prijzen van morgen binnenkomen) in `docker compose logs venuspilot` of de `[SHADOW MODE]`-meldingen logische `CHARGE` / `HOLD` / `DISCHARGE` / `EXPORT`-keuzes laten zien zonder fouten.
5. **EV-webhook (als je een EV hebt):** Test `POST /api/ev` met `{"charging": true}` (`EV_PAUSE` schakelt direct in) en daarna `{"charging": false}` (laat na 45 s los).

### Live gaan

1. Controleer dat `WEBHOOK_SECRET` in `.env` gevuld is met een sterk willekeurig geheim.
2. Zet `DRY_RUN=false` in `.env` (en in `config/config.yaml` onder `battery.driver.dry_run` als dat daar is ingesteld).
3. Herstart `venuspilot`:
   ```bash
   docker compose up -d venuspilot
   ```

---

## 6. Domotica- & EV-koppeling (generieke HTTP-API)

Omdat de HTTP-API van VenusPilot merk-onafhankelijk is, werkt hij met **elk** domoticasysteem (Home Assistant, Homey, Node-RED, Domoticz of scripts). Alle endpoints zijn interactief te testen op `http://<host-ip>:8080/docs`.

### `EV_PAUSE` aansturen vanuit elk domoticasysteem

```bash
# EV-laden gestart (schakelt EV_PAUSE in binnen <1 s):
curl -X POST http://<host-ip>:8080/api/ev \
  -H "Content-Type: application/json" \
  -H "X-API-Key: <JOUW_WEBHOOK_SECRET>" \
  -d '{"charging": true}'

# EV-laden gestopt (laat los na 45 s debounce):
curl -X POST http://<host-ip>:8080/api/ev \
  -H "Content-Type: application/json" \
  -H "X-API-Key: <JOUW_WEBHOOK_SECRET>" \
  -d '{"charging": false}'
```

### Handmatige override

```bash
# Forceer HOLD, CHARGE, DISCHARGE, EXPORT, of keer terug naar AUTO:
curl -X POST http://<host-ip>:8080/api/override \
  -H "Content-Type: application/json" \
  -H "X-API-Key: <JOUW_WEBHOOK_SECRET>" \
  -d '{"mode": "CHARGE", "duration_minutes": 90, "charge_power_w": 800, "target_soc_pct": 90}'
```

### Live zonne-opwek aanleveren (`POST /api/pv`, optioneel)

Heb je zonnepanelen en wil je dat VenusPilot `pv_factor` en de dagblokken (`morning`/`afternoon`) kalibreert, stuur dan elke 30–60 s het actuele PV-vermogen (of 15m-historie) vanaf je omvormer of domotica-hub:

```bash
curl -X POST http://<host-ip>:8080/api/pv \
  -H "Content-Type: application/json" \
  -H "X-API-Key: <JOUW_WEBHOOK_SECRET>" \
  -d '{"power_w": 1450.0}'
```

### Dashboards insluiten & alarmen uitlezen

- Sluit `http://<host-ip>:8080/live` of `http://<host-ip>:8080/schedule` in als web-/iframe-kaart in Homey Dashboard, Home Assistant of je browser (houd poort `8080` strikt op je lokale LAN of VPN zoals Tailscale).
- Poll `GET /api/status` vanuit een domotica-hub (of een aparte Homey SDK 3-app) voor live telemetrie, kalibratie en gestructureerde `alarms` (`battery_unreachable`, `circuit_breaker_open`, `meter_stale`, `epex_fallback`, `planner_error`).

<details>
<summary><strong>Proxmox / Debian 13 (Trixie) VM-tips (klik om uit te klappen)</strong></summary>

- **NTP / `timedatectl`:** Installeer op een kale Debian 13-VM `dbus` en `systemd-timesyncd` (`sudo apt install -y dbus systemd-timesyncd`) zodat `timedatectl` werkt en de klok exact blijft lopen op de kwartiergrenzen.
- **`qemu-guest-agent`:** Voer na `sudo apt install -y qemu-guest-agent` een **koude herstart** uit (`sudo poweroff` en daarna Start in Proxmox; een warme `reboot` activeert het virtio-serial kanaal niet).

</details>

---

## 7. Dagelijks beheer, rapportages & probleemoplossing

```bash
# Weekrapportage: besparing, kalibratie (P25/P50/P75) en hardware-schrijfacties
docker compose run --rm venuspilot python -m venuspilot.cli report --days 7

# Offline regret-analyse: vergelijk jouw praktijkresultaat met dom 24/7 en een LP-orakel
docker compose run --rm venuspilot python -m venuspilot.cli regret --days 14
docker compose run --rm venuspilot python -m venuspilot.cli regret --days 14 --deg 0.03

# Begrensde logs opvragen via HTTP (met automatische secret-masking)
curl -H "X-API-Key: <JOUW_WEBHOOK_SECRET>" "http://<host-ip>:8080/api/logs?level=WARNING&limit=50"
```

- **Automatische backups:** Elke nacht om `03:20` maakt VenusPilot automatisch een schone SQLite-backup in `/data/backups/` (7 dagen bewaard).
- **Veilig updaten:** Check een getagde release uit (`git fetch --tags && git checkout v0.1.0-rc.3`), bouw opnieuw met `docker compose build venuspilot` en herstart met `docker compose up -d venuspilot`. Omdat `p1-bridge` en `astrameter` los draaien, blijft je 1-seconde meterlus gewoon doorlopen.

### Snel problemen oplossen

| Symptoom | Waarschijnlijke oorzaak | Oplossing |
| :--- | :--- | :--- |
| `POST /api/ev` of `/api/override` geeft `503` | `DRY_RUN=false` terwijl `WEBHOOK_SECRET` leeg is | Vul een sterk `WEBHOOK_SECRET` in `.env` in en herstart `venuspilot`. |
| `probe-battery` krijgt time-out op Marstek | Wi-Fi i.p.v. UTP, verkeerd IP of een andere Modbus-client verbonden | Gebruik bekabeld UTP, check `MARSTEK_HOST` en zorg dat alleen VenusPilot `:502` gebruikt. |
| `/health` geeft direct na start `503` | Normaal in de eerste seconden tijdens opstarten | Wacht max. 2 minuten; bekijk anders `docker compose logs venuspilot`. |
| Accu blijft in `HOLD` tijdens zonnige piekuren | Verwachte zon dekt de last en prijs ligt onder de ontlaaddrempel | Kijk op `/schedule` voor de reden per kwartier; kalibratie leert in 3–7 dagen bij. |
| `p1-bridge` meldt `stale` | P1-dongle onbereikbaar of Local API staat uit | Controleer `P1_DONGLE_WS_URL` (`ws://<ip>/ws`) en `docker compose logs p1-bridge`. |
