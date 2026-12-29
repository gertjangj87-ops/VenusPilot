# VenusPilot — Installatie & Configuratie

> **Taal / Language:** [English](../installation_and_configuration.md) · **Nederlands** · [Overzicht (NL)](README.md) · [Architectuur (NL)](architecture_and_control.md)

Deze handleiding helpt je om VenusPilot op **elke Linux Docker-host** (Raspberry Pi, NAS, Linux VM, mini-pc of Proxmox) te installeren — van adapterkeuze en verbindingstests tot Shadow Mode, livegang en veilig updaten.

> [!NOTE]
> **Regionale standaardwaarden:** De voorbeeldtarieven zijn gericht op **Nederland** (2027 dynamisch tarief zonder saldering). Buiten Nederland pas je `location`, `prices` (`entsoe` ondersteunt vrijwel alle Europese biedzones) en `prices.tariff` aan op je eigen markt.

---

## 1. Kies je opstelling (Adapters & Compose-profielen)

VenusPilot draait als één kerncontainer (`venuspilot`) met optionele sidecars die je kiest via `COMPOSE_PROFILES` in `.env`:

| Onderdeel | Aanbevolen standaard | Ingebouwde alternatieven |
| :--- | :--- | :--- |
| **Thuisbatterij** (`battery.type`) | `marstek_venus_e3` (Modbus TCP `:502`) | `simulator` (volledige virtuele accu om zonder hardware te testen) |
| **1-seconde meter** (`COMPOSE_PROFILES`) | `p1-bridge,astrameter` (DSMR P1 + virtuele CT002/Shelly) | `p1-bridge,uni-meter`, `p1-bridge` (fysieke CT-klem of simulator), of *(leeg)* |
| **Prijzen & tarief** (`prices.type`) | `entsoe` (EU A44, `fallback_type: energyzero_nl`) of `energyzero_nl` (zero-config NL) | Tariefmodellen: `nl_dynamic_2027`, `fixed`, `passthrough` |
| **ML-voorspellingsstaart** (`COMPOSE_PROFILES`) | Optioneel `...,predictor` (`b3nn0/EpexPredictor`, aanbevolen `72u`) | Weglaten voor alleen officiële day-ahead prijzen (tot 36u) |
| **Zonvoorspelling** (`solar.type`) | `open_meteo` (gratis, multi-plane + DNI/DHI) | `none` (geen zonnepanelen — nul API-calls) |
| **Slimme meter** (`meter.type`) | `p1_bridge_http` | Zie [adapters/meters/](../../src/venuspilot/adapters/meters/README.md) |
| **Dashboards & domotica** | Ingebouwd `/live` & `/schedule` + Pure REST API (`/api/*`) | Losse Homey SDK 3-app, Home Assistant REST, Node-RED |

---

## 2. Voorbereiding & Hardware

1. **Docker-host:** Een Linux-machine op je lokale netwerk met Docker Engine + Docker Compose v2 (`docker compose version`) en werkende NTP-tijdsynchronisatie.
   - *RAM-advies:* `1 GB` is ruim voldoende voor `venuspilot + p1-bridge + astrameter`; geef de VM **`3–4 GB` RAM** als je ook het optionele `predictor`-profiel (`EpexPredictor`) aanzet.
2. **Vaste lokale IP-adressen (DHCP-reservering):** Geef je Docker-host, batterij, slimme-meterdongle en (indien gebruikt) domotica-hub een vast IP in je router.
3. **Batterij voorbereiden (referentie: Marstek Venus E 3.0):**
   - Sluit bekabeld aan via UTP en controleer firmware `V144+` (`V146`/`V148` zijn stabiel in de praktijk; update daarna niet blind).
   - Stel de **harde vermogenslimiet** in de officiële app in (bijv. `800 W` op een gedeelde groep).
   - **NL 800 W-praktijk & waarschuwing Marstek app-limiet:** De 800 W-norm op een gedeelde 16 A-eindgroep draait om **ontladen/terugleveren** (stroom die de groep extra belast buiten de 16 A-automaat om). Asymmetrisch netladen (bijv. `max_charge_w: 2500`, `max_discharge_w: 800` of `1200`) loopt elektrisch gewoon via de automaat — **maar let op:** als de officiële Marstek-app maar één gecombineerde hardwarelimiet (`800 W` vs. `2500 W`) kent, vervalt bij het verhogen naar `2500 W` de hardwarematige 800 W-ontlaadbegrenzing in de accu zelf. Verhoog de app-limiet daarom alleen op een eigen 16 A-groep, of wees je bewust dat ontlaadbegrenzing dan afhangt van de virtuele/CT-meter + VenusPilot.
   - Optionele gratis winst: zet de off-grid/back-up poort en Bluetooth uit in de app om het sluipverbruik te verlagen (~8–10 W i.p.v. ~18 W).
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
  - `p1-bridge,astrameter` *(standaard voor Marstek zonder fysieke CT)*
  - `p1-bridge,astrameter,predictor` *(voegt lokale `EpexPredictor` 72u–7d ML-staart toe)*
  - `p1-bridge,uni-meter` *(alternatieve virtuele meter — zie [deploy/realtime_meter/uni-meter/](../../deploy/realtime_meter/uni-meter/README.md))*
  - `p1-bridge` *(Shadow/Simulator Mode zonder fysieke accu, pre-hardware standby, of fysieke CT-klem)*
  - `p1-bridge,predictor` *(Shadow/Simulator Mode + `EpexPredictor`)*
- `DRY_RUN=true` — **start altijd in Shadow Mode** (strikte boolean: `true`/`false`; typfouten stoppen direct bij opstarten).
- `MARSTEK_HOST=` — het vaste LAN-IP van je accu (bijv. `192.168.1.50`), of leeg laten voor pre-hardware standby.
- `P1_DONGLE_WS_URL=ws://<dongle-ip>/ws` — exact WebSocket-adres van je DSMR P1-dongle.
- `ENTSOE_API_KEY=` — optioneel gratis ENTSO-E Transparency Platform token (alleen nodig bij `prices.type: entsoe`).
- `WEBHOOK_SECRET` — maak een willekeurig geheim (`openssl rand -hex 24`). Verplicht vóórdat je naar `DRY_RUN=false` gaat (beveiligde endpoints blokkeren fail-closed met HTTP `503` als dit leeg is).

### 3.2 `config/config.yaml` controleren

Loop de modulaire secties in `config/config.yaml` langs:

- **`location`:** Je breedtegraad, lengtegraad en tijdzone (`Europe/Amsterdam`).
- **`battery`:**
  - `type`: `marstek_venus_e3` of `simulator`.
  - Aanbevolen Marstek Venus E 3.0 venster: `min_soc_pct: 15.0`, `max_soc_pct: 100.0`, `usable_capacity_kwh: 4.10` (geeft ~14 uur sluipbuffer boven de 12% BMS-afslag; Calibration 2.0 verfijnt `measured_usable_kwh` automatisch).
  - Vermogen & optioneel 2-traps rendement: stel `max_charge_w`, `max_discharge_w` in, plus optioneel `charge_low_tier_w` / `discharge_low_tier_w` (bijv. `1500 W`) en `*_high_tier_rte_penalty` (bijv. `0.03`). Zet penalty op `0.0` (of `low_tier_w >= max_w`) voor 1-traps gedrag.
  - `degradation_eur_per_kwh`: standaard `0.02` €/kWh ontladen.
- **`prices`:**
  - `type`: `entsoe` (EU-breed officieel A44 met `bidding_zone: "NL"` en `fallback_type: "energyzero_nl"`) of `energyzero_nl` (zero-config NL).
  - `forecast`: zet `enabled: true`, `type: "epex_predictor"`, `horizon_hours: 72`, `uncertainty_eur_kwh: 0.0` als je het `predictor`-profiel gebruikt.
  - `tariff`: pas `vat_rate`, `buy_markup_eur_kwh`, `energy_tax_eur_kwh`, `sell_bonus_eur_kwh` en optioneel `sell_bonus_multiplier` (alleen toegepast bij `spot > 0`) aan op jouw contract.
- **`solar`:** Gebruik `type: "open_meteo"` met één of meer dakvlakken (`kwp`, `tilt`, `azimuth` waarbij `0` = Zuid, `-90` = Oost, `+90` = West) — of zet `type: "none"` als je geen zonnepanelen hebt.
- **`planner`:**
  - `ev_block_grid_charging`: standaard `false` laat de accu meeladen tijdens goedkope EV-nachten (prima bij 3-fasen of dynamische load-balancing). **Zet op `true` bij een 1-fase aansluiting of gedeelde groep zonder dynamische load-balancing.**
  - `ev_lookahead_quarters`: standaard `8` (2 uur lookahead tijdens actief EV-laden).
  - `allow_grid_export_arbitrage`: standaard `true` schakelt `EXPORT` in op echt lucratieve spreads (zet `false` voor alleen eigen huisverbruik).
- **`calibration`:**
  - `pv_multiplane_enabled`: standaard `true` (valideert een 4-vlaks NNLS-zonmodel op Open-Meteo DNI/DHI eerst in schaduw vóór het in te mengen).
  - `load_profile_blocks`: vijf aaneengesloten dagdelen over `[0, 24)` (schakelt na ≥ 7 dagen automatisch door naar een 24-uurs weekdag/weekend-profiel). Alleenstaanden met laag nachtverbruik (~100 W) kunnen `min_w` van `night` op `80` zetten.
- **AstraMeter laaglast-drempel (optioneel):** Zet in `config/astrameter/config.ini` `MIN_DISCHARGE_POWER = 60` en `MIN_POWER_HYSTERESIS = 30` (laat `MIN_CHARGE_POWER = 0`) om onzuinig laaglast-ontladen te vermijden zonder zonopslag te blokkeren.

### 3.3 Pre-hardware standby & Simulator Mode

Je kunt VenusPilot al **vóór** levering van je accu draaien om echte P1-data te verzamelen, je huisverbruik te kalibreren en live schema's te bekijken:
- **Pre-hardware standby:** Zet `COMPOSE_PROFILES=p1-bridge` en laat `MARSTEK_HOST=` leeg in `.env` (nul batterij-polls of outage-alarmen).
- **Volledige virtuele accu (`simulator`):** Zet `COMPOSE_PROFILES=p1-bridge` (of `p1-bridge,predictor`) en `BATTERY_TYPE=simulator` in `.env` om laden, ontladen, SoC en dagbesparing realistisch mee te simuleren op je echte P1-meter en live prijzen.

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

# 2. Test batterijverbinding en firmwaregedrag (Gen 3 34002 x0,1% + legacy 32104 SoC)
docker compose run --rm venuspilot python -m venuspilot.cli probe-battery
docker compose run --rm venuspilot python -m venuspilot.cli probe-battery --test-neutral --test-charge-order

# 3. Draai een eenmalig plan op live prijzen en zonvoorspelling
docker compose run --rm venuspilot python -m venuspilot.cli plan-once --soc 50 --use-db --all
```

> **Waarom `plan-once` kan afwijken van `/schedule`:** Zonder `--use-db` gebruikt `plan-once` standaard startkalibratie zonder SQLite-balanshistorie. Daarnaast werkt `mode_hysteresis_eur` alleen op het actieve kwartier (`t = 0`) t.o.v. de live vorige stand.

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
2. **Dashboards:** Open `http://<host-ip>:8080/live` (energiestroom, 10m-grafiek & Calibration 2.0) en `http://<host-ip>:8080/schedule` (strategisch LP-schema) — beide tonen de badge `SHADOW MODE`.
3. **1-seconde nul-op-de-meter:** Zet een waterkoker (~2 kW) aan en controleer dat de batterij (via fysieke CT of AstraMeter/`uni-meter`) binnen ~1 seconde bijregelt.
4. **Beslissingen in Shadow Mode:** Kijk rond `13:05–13:15` (wanneer officiële prijzen van morgen binnenkomen) in `docker compose logs venuspilot` of `[SHADOW MODE]` logische transities laat zien zonder fouten.
5. **EV-webhook (als je een EV hebt):** Test `POST /api/ev` met `{"charging": true}` (`EV_PAUSE` schakelt direct in) en daarna `{"charging": false}` (laat na 45 s los).

### Live gaan

1. Controleer dat `WEBHOOK_SECRET` in `.env` gevuld is met een sterk willekeurig geheim.
2. Zet `DRY_RUN=false` in `.env` (en in `config/config.yaml` onder `battery.driver.dry_run` als dat daar is ingesteld).
3. Herstart de stack:
   ```bash
   docker compose up -d
   ```

---

## 6. Domotica- & EV-koppeling (generieke HTTP-API)

Omdat de HTTP-API van VenusPilot merk-onafhankelijk is, werkt hij met **elk** domoticasysteem (Homey, Home Assistant, Node-RED, Domoticz of scripts). Alle endpoints zijn interactief te testen op `http://<host-ip>:8080/docs`.

### `EV_PAUSE` aansturen (`POST /api/ev`)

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

### Aanwezigheid doorgeven (`POST /api/state`, optioneel)

Schakel naar `away` bij **een hele dag weg of vakantie** zodat de planner rekent met je geleerde `away_base_load_w`-vloer en die kwartieren uitsluit van het normale verbruiksprofiel. Niet gebruiken voor korte boodschappen (1–2 uur). Met een optionele `ttl_hours` keert hij altijd vanzelf terug naar `home`:

```bash
curl -X POST http://<host-ip>:8080/api/state \
  -H "Content-Type: application/json" \
  -H "X-API-Key: <JOUW_WEBHOOK_SECRET>" \
  -d '{"state": "away", "ttl_hours": 72}'
```

### Live zonne-opwek aanleveren (`POST /api/pv`, optioneel)

Stuur periodiek (elke **30–60 s**, ook bij gelijkblijvend vermogen) het actuele PV-vermogen door zodat VenusPilot `pv_factor`, PV multi-plane gewichten en dagblokken nauwkeurig kan kalibreren:

```bash
curl -X POST http://<host-ip>:8080/api/pv \
  -H "Content-Type: application/json" \
  -H "X-API-Key: <JOUW_WEBHOOK_SECRET>" \
  -d '{"power_w": 1450.0}'
```

### Handmatige override (`POST /api/override`)

```bash
# Forceer HOLD, CHARGE, DISCHARGE, EXPORT, of keer terug naar AUTO (blijft bewaard na herstart):
curl -X POST http://<host-ip>:8080/api/override \
  -H "Content-Type: application/json" \
  -H "X-API-Key: <JOUW_WEBHOOK_SECRET>" \
  -d '{"mode": "CHARGE", "duration_minutes": 90, "charge_power_w": 1500, "target_soc_pct": 90}'
```

### Dashboards insluiten & alarmen uitlezen

- Sluit `http://<host-ip>:8080/live` of `http://<host-ip>:8080/schedule` in als web-/iframe-kaart in Homey Dashboard, Home Assistant of je browser (houd poort `8080` strikt op je lokale LAN of VPN zoals Tailscale).
- Poll `GET /api/status` en `GET /api/live` vanuit je domotica-hub (of een losse Homey SDK 3-app) voor live telemetrie, dagtotalen (`today`), `pv_charging`, `curtail_pv_recommended`, Calibration 2.0 en gestructureerde `alarms`.

<details>
<summary><strong>Proxmox / Debian 13 (Trixie) VM-tips (klik om uit te klappen)</strong></summary>

- **NTP / `timedatectl`:** Installeer op een kale Debian 13-VM `dbus` en `systemd-timesyncd` (`sudo apt install -y dbus systemd-timesyncd`) zodat containerklokken exact op de kwartiergrenzen blijven lopen.
- **`qemu-guest-agent` & RAM-wijzigingen:** Voer na `sudo apt install -y qemu-guest-agent` of een RAM-aanpassing in Proxmox een **koude herstart** uit (`sudo poweroff` en daarna Start in Proxmox; een warme `reboot` activeert virtio-serial of nieuw RAM niet).
- **Docker DNS na VM-reboot:** Mocht DNS in containers direct na een VM-herstart weigeren (DHCP-race), zet dan vaste fallback-DNS in `/etc/docker/daemon.json` (bijv. `{"dns": ["192.168.1.1", "1.1.1.1"]}`) en herstart Docker.

</details>

---

## 7. Dagelijks beheer, veilig updaten & probleemoplossing

```bash
# Weekrapportage: besparing, kalibratie en hardware-schrijfacties
docker compose run --rm venuspilot python -m venuspilot.cli report --days 7

# Offline regret-analyse: vergelijk jouw praktijkresultaat met dom 24/7 en een LP-orakel
docker compose run --rm venuspilot python -m venuspilot.cli regret --days 14
docker compose run --rm venuspilot python -m venuspilot.cli regret --days 14 --deg 0.03

# Begrensde logs opvragen via HTTP (met automatische secret-masking)
curl -H "X-API-Key: <JOUW_WEBHOOK_SECRET>" "http://<host-ip>:8080/api/logs?level=WARNING&limit=50"
```

- **Automatische backups:** Elke nacht om `03:20` maakt VenusPilot automatisch een schone SQLite-backup in `/data/backups/` (7 dagen bewaard).
- **Veilig updaten (`scripts/deploy.sh`):** Rol altijd een getagde release uit met het meegeleverde script; dat bouwt `venuspilot` met `--pull`, herstart **alle** actieve profielservices (`venuspilot` + `p1-bridge`, zodat ze op exact dezelfde image-versie blijven), wacht op `/health` en ruimt oude images op:
  ```bash
  ./scripts/deploy.sh v0.1.0-rc.31                  # standaard release-deploy
  ./scripts/deploy.sh v0.1.0-rc.31 --pull-sidecars  # vernieuw ook epexpredictor / astrameter / uni-meter
  ```

### Snel problemen oplossen

| Symptoom | Waarschijnlijke oorzaak | Oplossing |
| :--- | :--- | :--- |
| `POST /api/ev` of `/api/override` geeft `503` | `DRY_RUN=false` terwijl `WEBHOOK_SECRET` leeg is | Vul een sterk `WEBHOOK_SECRET` in `.env` in en draai `docker compose up -d`. |
| `probe-battery` krijgt time-out op Marstek | Wi-Fi i.p.v. UTP, verkeerd IP of een andere Modbus-client verbonden | Gebruik bekabeld UTP, check `MARSTEK_HOST` en zorg dat alleen VenusPilot `:502` gebruikt. |
| `/health` geeft direct na start `503` | Normaal in de eerste seconden tijdens opstarten | Wacht max. 2 minuten; bekijk anders `docker compose logs venuspilot`. |
| Accu blijft in `HOLD` overdag terwijl SoC vol is | Prijs ligt onder de ontlaaddrempel (lading wordt bewaard voor duurdere avondpiek) | Hover/tik op een balk in `/schedule` voor de exacte schaduwprijs (`dis > € ...`). |
| `EpexPredictor`-staart ontbreekt direct na reboot | `epexpredictor` traint LightGBM nog (~1–2 min na opstart) | VenusPilot herprobeert automatisch bij boot (4 × 25 s) en ververst elke 2 min tot hij klaar is. |
| `p1-bridge` meldt `stale` | P1-dongle onbereikbaar of Local API staat uit | Controleer `P1_DONGLE_WS_URL` (`ws://<ip>/ws`) en `docker compose logs p1-bridge`. |
