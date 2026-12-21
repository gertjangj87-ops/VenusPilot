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
| **Domotica** (`smarthome.type`) | `homey` (Local API + AVD + alerts) | `none` (standalone — ingebouwd `/schedule` + HTTP-API) |

---

## 2. Voorbereiding & Hardware

1. **Docker-host:** Een Linux-machine op je lokale netwerk met Docker Engine + Docker Compose v2 (`docker compose version`) en werkende NTP-tijdsynchronisatie.
2. **Vaste lokale IP-adressen (DHCP-reservering):** Geef je Docker-host, batterij, slimme-meterdongle en (indien gebruikt) domotica-hub een vast IP in je router.
3. **Batterij voorbereiden (referentie: Marstek Venus E 3.0):**
   - Sluit bekabeld aan via UTP en controleer firmware `V144+` (update daarna niet blind).
   - Stel de **harde vermogenslimiet** in de officiële app in (bijv. `800 W` op een gedeelde groep).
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

Belangrijkste instellingen in `.env`:

- `COMPOSE_PROFILES`:
  - `p1-bridge,astrameter` *(standaard — virtuele CT002/Shelly over UDP)*
  - `p1-bridge,uni-meter` *(alternatieve virtuele meter — zie [deploy/realtime_meter/uni-meter/](../../deploy/realtime_meter/uni-meter/README.md))*
  - `p1-bridge` of leeg *(bij een fysieke CT-klem of accu met eigen P1-aansluiting)*
- `DRY_RUN=true` — **start altijd in Shadow Mode** (volledige planning en uitlezing, nul schrijfacties naar de accu).
- `MARSTEK_HOST` / `HOMEY_DONGLE_WS_URL` — je vaste lokale IP-adressen.
- `WEBHOOK_SECRET` — maak een willekeurig geheim (`openssl rand -hex 24`). Verplicht vóórdat je naar `DRY_RUN=false` gaat (beveiligde endpoints blokkeren in live mode als dit leeg is).
- `HOMEY_BASE_URL`, `HOMEY_API_KEY`, `HOMEY_AVD_DEVICE_ID` — alleen nodig bij `smarthome.type: "homey"`.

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
- **`smarthome`:** Kies `type: "homey"` (met optioneel `ev_device_id` en Insights-ID's) of `type: "none"` voor standalone gebruik.

> **Upgraden vanaf een oudere platte `config.yaml`?** De oude secties (`modbus:`, `tariff:`, `pv_planes:`, `p1_bridge:`, `homey:`) blijven automatisch volledig ondersteund.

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

# 2. Test batterijverbinding en firmwaregedrag (voor Marstek Venus E 3.0)
docker compose run --rm venuspilot python -m venuspilot.cli probe-battery
docker compose run --rm venuspilot python -m venuspilot.cli probe-battery --test-neutral --test-charge-order

# 3. Draai een eenmalig 36-uurs plan op live prijzen en zonvoorspelling
docker compose run --rm venuspilot python -m venuspilot.cli plan-once --soc 50

# 4. Optioneel: controleer domotica-koppeling (bij smarthome.type = homey)
docker compose run --rm venuspilot python -m venuspilot.cli probe-smarthome
```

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
2. **Dashboard:** Open `http://<host-ip>:8080/schedule` in je browser — prijsbalken, geplande standen, redenen en de badge `SHADOW MODE` worden netjes getoond.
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

### Dashboard insluiten

Sluit `http://<host-ip>:8080/schedule` in als web-/iframe-kaart in Home Assistant, Homey Dashboard of je browser (houd de poort op je lokale LAN of VPN zoals Tailscale).

<details>
<summary><strong>Referentie-koppeling: Homey Pro / Self-Hosted (klik om uit te klappen)</strong></summary>

1. **Local API Key aanmaken:** Homey Web App → *Instellingen → API Keys* → maak een sleutel aan met rechten op Apparaten, Insights en Logica. Vul die in bij `HOMEY_API_KEY` in `.env`.
2. **Advanced Virtual Device (Device Capabilities-app):** Voeg 7 velden toe die overeenkomen met `smarthome.options.avd_capabilities` in `config.yaml` (`measure_battery`, `measure_power`, `string_mode`, `number_base_load`, `number_pv_factor`, `number_rte`, `number_savings_today`) en zet het apparaat-UUID in `HOMEY_AVD_DEVICE_ID`.
3. **Alert-flow:** Maak een Flow op *Logica → Webhook `venuspilot_alert` ontvangen* en stuur een pushmelding met de meegeleverde `Tag`.
4. **EV-flows:** Stuur via Logica HTTP `POST` naar `http://<host-ip>:8080/api/ev` met header `X-API-Key: <WEBHOOK_SECRET>` zodra je laadpaal start (`{"charging": true}`) en stopt (`{"charging": false}`). Vul optioneel `ev_device_id` in `config.yaml` in als polling-vangnet.
5. **Controleren:** Draai `docker compose run --rm venuspilot python -m venuspilot.cli probe-smarthome`.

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
| `p1-bridge` meldt `stale` | P1-dongle onbereikbaar of Local API staat uit | Controleer `HOMEY_DONGLE_WS_URL` en `docker compose logs p1-bridge`. |
