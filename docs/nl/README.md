# VenusPilot (Nederlands)

> **Taal / Language:** [English (primary)](../../README.md) · **Nederlands**

VenusPilot is een lokale regelaar voor de Marstek Venus E 3.0 thuisbatterij, gebouwd voor Docker (bijvoorbeeld op Proxmox) in combinatie met AstraMeter en Homey Pro / Self-Hosted.

Het idee is simpel: de batterij vullen met eigen zonnestroom of goedkope netstroom, en die energie gebruiken wanneer stroom het duurst is. Voor een paar cent verschil blijft hij gewoon stil staan, zodat je de accu niet onnodig verslijt.

> [!NOTE]
> **Focus op Nederland:** VenusPilot is specifiek ontwikkeld en gekalibreerd voor **Nederland** (Nederlandse 2027 dynamische tarieven zonder saldering, Nederlandse 15-minuten EPEX SPOT via EnergyZero, DSMR P1-slimme meters, Nederlandse 800 W stekkerregels, `Europe/Amsterdam` en Nederlandse verbruiks-/PV-cijfers). Energiebelasting, btw, terugleververgoedingen, nettarieven (zoals het Belgische capaciteitstarief of Duitse EEG-regels), stekkerregels en stroommarkt-biedzones verschillen sterk per land — **alle kosten-, besparings-, terugverdientijd- en optimalisatie-uitkomsten kunnen buiten Nederland dus aanzienlijk afwijken** en vereisen aanpassing van `config.yaml` (en mogelijk de prijs-/meterbron).

## Hoe het werkt

### Twee snelheden

De aansturing is opgesplitst in twee losse taken:

- **Elke seconde:** het netto verbruik van de slimme meter wordt continu uitgelezen. Gaat de waterkoker aan of trekt er een wolk voor de zon, dan regelt de batterij binnen ongeveer een seconde bij om het verbruik op nul te houden.
- **Elk kwartier:** de planner kijkt tot 36 uur vooruit met echte kwartierprijzen (inclusief die van morgen zodra ze rond 13:05 bekend zijn) en een lokale zonvoorspelling. Zo weet hij niet alleen wat stroom nu kost, maar ook hoeveel zon er nog aankomt.

### Rekenwerk in plaats van AI

De planning is geen zwarte doos, maar een gewone wiskundige berekening (Linear Programming met SciPy HiGHS). Bij elk kwartier tellen de werkelijke kosten mee: het omzettingsverlies van de batterij (`measured_rte`), een vast bedrag voor slijtage (`€ 0,02/kWh`), een kleine extra marge op netladen en terugleverhandel (`€ 0,01/kWh`) en aparte prijzen voor inkopen en terugleveren (ook bij negatieve prijzen). De batterij laadt alleen uit het net of levert terug aan het net als het prijsverschil die kosten ook echt goedmaakt.

Per kwartier kiest VenusPilot een van vijf standen (de Engelstalige standnamen in de API, logs, widget en Homey):

- **Laden (`CHARGE`):** goedkope of negatieve stroom uit het net halen voor een duurdere piek later, maar alleen zoveel als er nog bij past naast de verwachte zon.
- **Ontladen (`DISCHARGE`):** opgeslagen stroom inzetten tijdens de duurste kwartieren van de dag (en zonoverschot ondertussen automatisch opvangen).
- **Handelen / Terugleveren (`EXPORT`):** opgeslagen stroom via Force Discharge (`42010 = 2`, `42021 = W`) actief terugleveren aan het net op zeldzame, echt lucratieve prijspieken waarop teruglevering meer oplevert dan laad-/alternatieve kosten + RTE + slijtage + marge (`allow_grid_export_arbitrage: true`).
- **Vasthouden (`HOLD`):** de lading bewaren voor later. Schijnt de zon toch harder dan verwacht, dan wordt dat overschot nog steeds automatisch opgeslagen.
- **EV-pauze (`EV_PAUSE`):** schakelt direct in (`< 1 s`) zodra de auto begint te laden, zodat de thuisbatterij niet met extra omzettingsverlies leegloopt in de auto.

Kleine prijsschommelingen worden genegeerd (`mode_hysteresis_eur: 0.015`, `min_charge_block_quarters: 2`), zodat de accu niet om het kwartier heen en weer schakelt.

### Past zich vanzelf aan

Je hoeft geen weekschema's of feestdagen in te vullen. Op basis van de afgelopen week (met exponentiële recentheidsweging, halveringstijd 5 dagen) leert VenusPilot gewogen `P25`/`P50`/`P75`-verbruikskwantielen in vijf dagdelen: `night` (00–07), `morning` (07–12), `afternoon` (12–17), `evening_peak` (17–21) en `late_evening` (21–24), waarbij de Tukey trimean (`0,25·P25 + 0,50·P50 + 0,25·P75`) de centrale LP-last stuurt en `P75` de PV-unmasking beschermt. Een avondje uit eten of een losse wasdag verandert weinig, maar draait tijdens een hittegolf elke middag de airco, dan schuift de planning binnen een paar dagen mee. Op eenzelfde manier houdt hij bij hoeveel je panelen echt opwekken vergeleken met het weerbericht (`pv_factor`), en hoe efficiënt de batterij in de praktijk is (`measured_rte`).

### Lokaal en veilig

Alles draait op je eigen netwerk. Bij het laden uit het net geeft VenusPilot altijd een maximaal stoppercentage (`42011 TARGET_SOC`) rechtstreeks door aan de batterij. Valt je server of het internet uit, dan stopt de batterij zelf en valt alles terug op normaal eigenverbruik. Na elke schakeling controleert de software via read-back of de batterij ook echt heeft geluisterd, met een drift circuit breaker tegen EEPROM-slijtage.

Elke een à twee weken laadt hij de accu een keer helemaal vol tot 100% om de LFP-cellen in balans te houden. Dat doet hij bij voorkeur op zonnige of goedkope momenten, en hij pauzeert tijdens prijspieken. In het `/schedule`-dashboard zie je per tijdsblok waarom die stand is gekozen.

Een paar beperkingen zijn er natuurlijk ook: op de eerste dag van een hittegolf of bij een onverwachte kookavond weet VenusPilot niet vooraf dat je meer gaat verbruiken. Hij rekent wel elk kwartier opnieuw vanaf het echte accupercentage. Verwacht geen geldmachine, maar een systeem dat rustig en voorspelbaar uit de batterij haalt wat er realistisch in zit.

## Technische opzet

Het geheel bestaat uit drie Docker-containers:

1. **`p1-bridge`** (`0.0.0.0:8081`, op de host alleen `127.0.0.1:8081`)
   Leest via een auto-reconnecting WebSocket de rauwe DSMR-stroom van de Homey Energy Dongle, valideert strikt op ASCII en CRC16 (`allow_empty_crc=False`), berekent het gesaldeerde netto vermogen (`1-0:1.7.0 - 1-0:2.7.0`) en serveert dit op `/api/p1`. Omdat dit een losse container is, onderbreken updates van `venuspilot` de 1-seconde-lus niet.
2. **`astrameter`** (`network_mode: host`)
   Emuleert een virtuele Marstek CT002 over UDP op basis van `http://127.0.0.1:8081/api/p1`. De Marstek draait in *Self-Consumption* en regelt zelf in ongeveer 0,6 tot 1,0 seconde naar nul-op-de-meter.
3. **`venuspilot`** (poort `8080` + SQLite WAL)
   - Haalt 15-minuten EPEX-prijzen (96 per dag via EnergyZero Public v1) en Open-Meteo 15m GTI op, en cachet beide in SQLite zodat herstarts tijdens een tijdelijke API-storing gewoon doorplannen.
   - Berekent elk kwartier (`:00/:15/:30/:45 + 3s`) en bij EV-events het 36-uurs plan met SciPy HiGHS in AC-ontlaadbare kWh (`0..4,70 kWh` over `12%..100%` SoC). Standaard ingesteld op 2027 Zonneplan-tarieven (`1.21 * epex + 0.1265` inkoop, `epex + 0.0200` teruglevering), `€ 0,02/kWh` afschrijving per ontladen kWh, `€ 0,01/kWh` arbitragemarge en gesplitste eigenverbruik- vs. terugleverhandel (`allow_grid_export_arbitrage: true`).
   - Stuurt de Marstek aan via Modbus TCP (`:502`, met `timeout=2s`, `retries=0`, `reconnect_delay=0` en TCP-keepalives) met `42011 TARGET_SOC` als crash-vangnet, Force Discharge (`42010=2` / `42021=W`) voor `EXPORT`, per-register write-on-change, read-back controle, drift circuit breaker, een BMS 0%-glitchfilter en 7–14-daagse 100%-celbalancering.
   - Kalibreert het 5-dagdelenprofiel (`load_profile_w`, recentheidsgewogen `P25`/`P50`/`P75` Tukey trimean over 7 daggemiddelden), de fysieke `pv_factor` en de SoC-gecompenseerde `measured_rte` in SQLite (WAL, 4 tabellen incl. begrensde `event_log`), en maakt dagelijks om `03:20` een schone SQLite-backup (7 dagen bewaard).
   - Pusht 7 waarden (waarbij `Base load` het `night`-blok is) naar een Homey Advanced Virtual Device via een Homey Local API Key, biedt `/schedule` aan als iframe voor het Homey Dashboard (1 HTTP-request, nul `innerHTML`), en ontsluit begrensde logs (`GET /api/logs`) plus interactieve Swagger UI (`/docs`).

## HTTP-API en interactieve Swagger (`/docs`)

VenusPilot serveert zijn lokale LAN-API op poort `8080` met interactieve OpenAPI-documentatie op `http://<host-ip>:8080/docs` (Swagger UI, inclusief **Authorize** voor `X-API-Key`), `/redoc` en `/openapi.json`:

| Methode & pad | Auth (`X-API-Key`) | Doel |
| :--- | :---: | :--- |
| `GET /health` | Nee | Proces- en liveness-check (`200` / `503`) |
| `GET /api/status` | Nee | Live batterijtelemetrie, P1-meting, kalibratie, EV- en override-status |
| `GET /api/schedule` | Nee | Actueel 36-uurs LP-plan + widget-statusvelden (1 request) |
| `GET /schedule` | Nee | Zelfstandige HTML/SVG-widget voor Homey Dashboard |
| `GET /api/logs` | Ja | Read-only log-query over ringbuffer (`memory`) & SQLite `event_log` (`db`) met secret-masking |
| `POST /api/ev` | Ja | EV-laadsessie start (`EV_PAUSE` `< 1 s`) / stop (`45 s` debounce) webhook |
| `POST /api/override` | Ja | Tijdelijke handmatige override (`AUTO`, `CHARGE`, `HOLD`, `DISCHARGE`, `EXPORT`) |
| `GET /docs`, `/redoc`, `/openapi.json` | Nee | Interactieve Swagger UI, ReDoc en OpenAPI JSON-schema |

## Nederlandse & Engelstalige documentatie

- **[Praktische installatie- en configuratiehandleiding (NL)](installation_and_configuration.md):** uitgebreide stap-voor-stap gids voor Marstek, Homey Energy Dongle, Proxmox/Docker, `.env`, `config.yaml`, AstraMeter, Homey AVD & Flows, Shadow Mode checklist, live gaan, backups en probleemoplossing.
- **[Technische documentatie (NL)](architecture_and_control.md):** diepgaande uitleg over de drie lagen, DSMR/CRC16, tariefformule, LP-wiskunde, PV-unmasking, Modbus TCP registermap en schrijfvolgordes, watchdogs, celbalancering, kalibratie en faalmodus-matrix.
- **[Uitgebreid simulatieverslag & parameterstudie (EN)](../simulation_report.md):** gekalibreerde Nederlandse simulatie over 59 scenario's (~444.700 kwartieren) met 1/2/4-persoonshuishoudens, 1–3 accu's (800 W en onbegrensd), met/zonder PV, 23 gevoeligheidsanalyses (incl. `EXPORT`-handel en `0,00–0,10` slijtagedrempels) en 6 SVG-grafieken, na te draaien met `python scripts/simulate.py`.
- **[Git-werkwijze & releaseproces (EN)](../git_workflow.md):** lichtgewicht `main` / `develop` branch-model, Release Candidate (`v0.1.0-rc.x`) naar `v1.0.0`, Proxmox-deployment op tags en rollback.
- **[Engelstalige hoofddocumentatie](../../README.md):** [Installation & Configuration](../installation_and_configuration.md) · [Architecture & Control](../architecture_and_control.md).

## Snelstart (kort overzicht)

> Voor de volledige uitleg per stap, Homey-inrichting en controlelijst zie de [Praktische installatie- en configuratiehandleiding](installation_and_configuration.md).

```bash
# 1. Voorbeeldbestanden kopiëren en invullen (.env, config.yaml, astrameter/config.ini)
cp .env.example .env
cp config/config.yaml.example config/config.yaml
cp config/astrameter/config.ini.example config/astrameter/config.ini

# 2. Gedeelde Docker-image bouwen en verbindingen testen (vóór live-gang)
docker compose build p1-bridge
docker compose run --rm venuspilot python -m venuspilot.cli probe-modbus --test-neutral --test-charge-order
docker compose run --rm venuspilot python -m venuspilot.cli probe-homey
docker compose run --rm venuspilot python -m venuspilot.cli plan-once --soc 50

# 3. Starten in Shadow Mode (DRY_RUN=true in .env — nul Modbus-writes)
docker compose up -d

# 4. Na verificatie in Shadow Mode live gaan (zet DRY_RUN=false in .env)
docker compose up -d venuspilot

# 5. Weekrapportage & offline regret-analyse op je eigen data
docker compose run --rm venuspilot python -m venuspilot.cli report --days 7
docker compose run --rm venuspilot python -m venuspilot.cli regret --days 14
docker compose run --rm venuspilot python -m venuspilot.cli regret --days 14 --deg 0.03
```

## Lokaal ontwikkelen en testen

GitHub Actions (`.github/workflows/ci.yml`) draait bij elke push en pull request op `main` en `develop` (plus `v*`-tags) op `ubuntu-latest` (`linux/amd64`, Python 3.12) de strenge lockfile-installatie (`--require-hashes --no-deps`), `compileall`, `ruff check`, `config/config.yaml.example`-validatie, Markdown/LaTeX-controle (inclusief `docs/nl/`) en `pytest -v`. Zie de [Git-werkwijze](../git_workflow.md) voor het branch- en tagmodel.

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install --require-hashes --no-deps -r requirements.lock
pip install pytest pytest-asyncio respx ruff
PYTHONPATH=src pytest -v
ruff check src tests scripts
```
