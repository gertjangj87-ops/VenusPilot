# VenusPilot (Nederlands)

> **Taal / Language:** [English (primary)](../../README.md) · **Nederlands** · **Licentie:** [MIT](../../LICENSE)

**VenusPilot** is een open-source, 100% lokale optimizer voor thuisbatterijen — ontstaan voor de Marstek Venus E 3.0 en opgezet als een modulair **Core + Adapters**-platform met een schone lokale REST API en ingebouwde dashboards (`/live` en `/schedule`), zodat elk domoticasysteem (zoals een losse Homey SDK 3-app, Home Assistant of Node-RED) kan koppelen zonder domotica-code in de kern.

In plaats van de batterij blind 24/7 te laten ontladen of afhankelijk te zijn van een gesloten cloud-app, plant VenusPilot 36 uur vooruit op officiële kwartierprijzen (of tot 72 uur / 7 dagen met de optionele `epex_predictor`-voorspellingsstaart) met deterministische wiskunde (Linear Programming). De accu laadt op eigen zonoverschot of goedkope/negatieve stroom, ontlaadt tijdens de duurste kwartieren, levert alleen actief terug aan het net als dat echt uit kan, en blijft stil staan wanneer het prijsverschil de kosten niet goedmaakt.

> [!NOTE]
> **Standaardinstellingen gericht op Nederland:** Standaard is VenusPilot ingericht voor Nederland (2027 dynamische tarieven zonder saldering, EnergyZero NL 15-minuten EPEX SPOT, DSMR P1-slimme meter, `Europe/Amsterdam`). Omdat energiebelasting, btw, terugleverregels, net-/capaciteitstarieven en biedzones per land verschillen, **kunnen kosten en opbrengsten buiten Nederland afwijken** — pas `config.yaml` aan of gebruik/bouw een passende adapter in `adapters/prices/`.

---

## Hoe het werkt

### Twee gescheiden snelheden

- **Sub-seconde nul-op-de-meter (optionele snelle laag):** Een fysieke CT-klem of een lichte sidecar-container (zoals AstraMeter of `uni-meter`) geeft het actuele netto metervermogen door, zodat de batterij binnen ~1 seconde reageert op apparaten en wolken.
- **15-minuten strategische planning (`venuspilot`):** Elk kwartier rekent de planner 36–72+ uur vooruit met echte kwartierprijzen (`entsoe` of `energyzero_nl`, optioneel verlengd met `epex_predictor`) en meerdaagse zonvoorspelling, en kiest één van **vijf standen**:
  - **`CHARGE`** — Goedkope of negatieve netstroom laden, begrensd op wat naast de verwachte zon nog past.
  - **`DISCHARGE`** — Normale zelfconsumptie tijdens de duurste kwartieren (en zonoverschot ondertussen automatisch opvangen).
  - **`EXPORT`** — Opgeslagen stroom actief terugleveren aan het net wanneer de terugleverprijs hoger is dan laad-/alternatieve kosten, omzettingsverlies, slijtage en marge (wordt automatisch uitgeschakeld als een accu dit niet ondersteunt).
  - **`HOLD`** — Lading bewaren voor duurdere uren later, terwijl onverwacht zonoverschot nog steeds automatisch wordt opgeslagen.
  - **`EV_PAUSE`** — Schakelt direct (`< 1 s`) in zodra de auto laadt, zodat de thuisbatterij niet met extra verlies leegloopt in de EV.

### Zelflerend, lokaal en veilig

- **Geen handmatige schema's:** VenusPilot leert je verbruik over vijf dagdelen (`night`, `morning`, `afternoon`, `evening_peak`, `late_evening`) met recentheidsgewogen `P25`/`P50`/`P75`-kwantielen over de afgelopen week, plus de echte opbrengst van je panelen (`pv_factor`) en het werkelijke rendement van de accu (`measured_rte`).
- **Veilig als standaard:** Start altijd in **Shadow Mode (`DRY_RUN=true`)** zonder iets naar de accu te schrijven. Met write-on-change, terugleescontrole, een drift circuit breaker, BMS-glitchfilter, hardware stop-SoC en periodieke 7–14-daagse 100%-celbalancering die tijdens prijspieken pauzeert.
- **Pure API & ingebouwde dashboards:** Draait volledig zelfstandig met het ingebouwde `/live`-dashboard (energiestroom, 10m-grafiek en kalibratie), het strategische `/schedule`-dashboard en Swagger UI (`/docs`). Externe domoticasystemen (zoals een aparte Homey SDK 3-app of Home Assistant) praten rechtstreeks met de lokale REST API.

---

## Modulaire opzet (Core + Adapters)

Alles wat specifiek is voor een merk, land of domoticasysteem staat in een eigen adapter-map onder [`src/venuspilot/adapters/`](../../src/venuspilot/adapters/README.md) (of Docker Compose-profiel onder [`deploy/realtime_meter/`](../../deploy/realtime_meter/README.md)):

| Bouwsteen | Ingebouwde opties | Map & handleiding |
| :--- | :--- | :--- |
| **Thuisbatterij** | `marstek_venus_e3`, `simulator` | [adapters/batteries/](../../src/venuspilot/adapters/batteries/README.md) |
| **Prijzen & tarieven** | `energyzero_nl`, `entsoe` (EU A44 + `fallback_type`), `epex_predictor` (`nl_dynamic_2027`, `fixed`, `passthrough`) | [adapters/prices/](../../src/venuspilot/adapters/prices/README.md) |
| **Zonvoorspelling** | `open_meteo`, `none` (geen PV) | [adapters/solar/](../../src/venuspilot/adapters/solar/README.md) |
| **Slimme meter / P1** | `p1_bridge_http`, `dsmr_bridge` (`homey_dongle_ws`) | [adapters/meters/](../../src/venuspilot/adapters/meters/README.md) |
| **1s virtuele meter** | Compose-profielen: `astrameter`, `uni-meter`, of fysieke CT | [deploy/realtime_meter/](../../deploy/realtime_meter/README.md) |

Zie de **[Compatibiliteitsmatrix (EN)](../compatibility.md)** en **[Contributing Guide (EN)](../../CONTRIBUTING.md)** om zelf een nieuwe adapter toe te voegen.

---

## Snelstart (elke Docker-host)

> Zie de **[Installatie- en configuratiehandleiding](installation_and_configuration.md)** voor alle stappen, adapterkeuzes en de Shadow Mode controlelijst.

```bash
# 1. Voorbeeldbestanden kopiëren en adapters + COMPOSE_PROFILES kiezen
cp .env.example .env
cp config/config.yaml.example config/config.yaml
cp config/astrameter/config.ini.example config/astrameter/config.ini  # alleen bij AstraMeter

# 2. Eenmalig bouwen en adapters + hardware testen
docker compose build venuspilot
docker compose run --rm venuspilot python -m venuspilot.cli list-adapters
docker compose run --rm venuspilot python -m venuspilot.cli probe-battery --test-neutral --test-charge-order
docker compose run --rm venuspilot python -m venuspilot.cli plan-once --soc 50

# 3. Starten in Shadow Mode (DRY_RUN=true in .env — nul schrijfacties naar de accu)
docker compose up -d

# 4. Live gaan na controle in Shadow Mode (zet DRY_RUN=false in .env)
docker compose up -d venuspilot

# 5. Weekrapportage & offline regret-analyse op je eigen historie
docker compose run --rm venuspilot python -m venuspilot.cli report --days 7
docker compose run --rm venuspilot python -m venuspilot.cli regret --days 14 --deg 0.03
```

---

## Lokale HTTP-API & Dashboards (`/live`, `/schedule` & `/docs`)

VenusPilot serveert een lokale LAN-API op poort `8080` met interactieve Swagger UI op `http://<host-ip>:8080/docs`:

| Endpoint | Auth (`X-API-Key`) | Doel |
| :--- | :---: | :--- |
| `GET /health` | Nee | Proces- en scheduler-gezondheid (`200` / `503`) |
| `GET /api/live` | Nee | Realtime 1s-meter, afgeleid huisverbruik & RAM-gecachte accu (nul extra Modbus-polls) |
| `GET /api/status` | Nee | Batterij, meter, kalibratie (`P25`/`P50`/`P75` + 24u/7d nauwkeurigheid), EV, override & `alarms` |
| `GET /api/schedule` | Nee | Actueel 36-uurs plan + statusoverzicht (één request) |
| `GET /live` | Nee | Zelfstandig realtime energiestroom-, 10m-grafiek- & kalibratiedashboard |
| `GET /schedule` | Nee | Zelfstandig 36-uurs HTML/SVG-dashboard (ook als iframe in domotica) |
| `GET /api/logs` | Ja | Begrensde in-memory & SQLite event-logs met secret-masking |
| `POST /api/ev` | Ja | EV-laadsessie start (`EV_PAUSE` `< 1 s`) / stop (met debounce) |
| `POST /api/pv` | Ja | Optionele live zonne-opwek (`power_w`) of 15m PV-historie backfill (`slots`) |
| `POST /api/override` | Ja | Tijdelijke handmatige override (`AUTO`, `CHARGE`, `HOLD`, `DISCHARGE`, `EXPORT`) |

---

## Documentatie

- **[Installatie- en configuratiehandleiding (NL)](installation_and_configuration.md):** Stap-voor-stap opzet op elke Docker-host, adapterkeuze, Shadow Mode checklist, domotica/EV-koppeling en dagelijks beheer.
- **[Architectuur & aansturing (NL)](architecture_and_control.md):** Overzichtelijke uitleg van de twee snelheden, de LP-optimizer, zelfkalibratie, hardwareveiligheid en de modulaire adapter-architectuur.
- **[Compatibiliteitsmatrix (EN)](../compatibility.md):** Ondersteunde accu's, bronnen, support-tiers en maintainers.
- **[Simulatieverslag & parameterstudie (EN)](../simulation_report.md):** Gekalibreerde Nederlandse simulatie over 59 scenario's (~444.700 LP-berekeningen), 23 gevoeligheidsanalyses en 6 SVG-grafieken (`python scripts/simulate.py`).
- **[Engelstalige hoofddocumentatie](../../README.md) · [Contributing](../../CONTRIBUTING.md) · [Security](../../SECURITY.md) · [Git Workflow](../git_workflow.md)**

Uitgebracht onder de **[MIT-licentie](../../LICENSE)**.
