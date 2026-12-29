# VenusPilot (Nederlands)

> **Taal / Language:** [English (primary)](../../README.md) · **Nederlands** · **Licentie:** [MIT](../../LICENSE)

**VenusPilot** is een open-source, 100% lokale optimizer voor thuisbatterijen — opgezet als een modulair **Core + Adapters**-platform met een schone lokale REST API en ingebouwde webdashboards (`/live` en `/schedule`), zodat elk domoticasysteem (zoals een losse Homey SDK 3-app, Home Assistant of Node-RED) kan koppelen zonder domotica-code in de kern.

In plaats van de batterij blind 24/7 te laten ontladen of afhankelijk te zijn van een gesloten cloud-app, plant VenusPilot 36 uur vooruit op officiële kwartierprijzen — en optioneel tot **72 uur–7 dagen** met een lokale ML-voorspellingsstaart (`b3nn0/EpexPredictor`) — via deterministische Linear Programming (SciPy HiGHS). De accu laadt op zonoverschot of goedkope/negatieve stroom, ontlaadt tijdens de duurste kwartieren, levert alleen actief terug aan het net als dat echt loont en blijft stil staan wanneer het prijsverschil de kosten niet goedmaakt.

> [!NOTE]
> **Standaardinstellingen gericht op Nederland:** Standaard is VenusPilot ingericht voor Nederland (2027 dynamische tarieven zonder saldering, `entsoe` / `energyzero_nl` 15-minuten EPEX SPOT, DSMR P1-slimme meter, `Europe/Amsterdam`). Omdat energiebelasting, btw, terugleverregels, capaciteitstarieven en biedzones per land verschillen, **kunnen kosten en opbrengsten buiten Nederland afwijken** — pas `prices/` en `tariff` aan voor jouw lokale markt.

---

## Hoe het werkt

### Twee gescheiden snelheden

- **Sub-seconde nul-op-de-meter (optionele snelle laag):** Een fysieke CT-klem of een lichte sidecar (zoals AstraMeter met laaglast-hysterese of `uni-meter`) geeft het actuele netto metervermogen door, zodat de batterij binnen ~1 seconde reageert op apparaten en wolken.
- **15-minuten strategische planning (`venuspilot`):** Elk kwartier rekent de LP-optimizer over officiële kwartierprijzen (plus optioneel een `EpexPredictor`-staart, aanbevolen `72u` / `288` kwartieren) en meerdaagse zonvoorspellingen, met optioneel **2-traps rendement** (standaard zuinig in de sweet spot en alleen opschalen naar vol vermogen als het prijsverschil dat goedmaakt). De planner kiest één van **vijf standen**:
  - **`CHARGE`** — Goedkope of negatieve netstroom laden, begrensd op wat naast de verwachte zon nog past.
  - **`DISCHARGE`** — Normale zelfconsumptie tijdens de duurste kwartieren (en zonoverschot ondertussen automatisch opvangen).
  - **`EXPORT`** — Opgeslagen stroom actief terugleveren aan het net wanneer de terugleverprijs hoger is dan laad-/alternatieve kosten, omzettingsverlies, slijtage en marge (automatisch uit als een accu dit niet ondersteunt).
  - **`HOLD`** — Lading bewaren voor duurdere uren later, terwijl onverwacht zonoverschot nog steeds automatisch wordt opgeslagen.
  - **`EV_PAUSE`** — Schakelt direct (`< 1 s`) in zodra de auto laadt, zodat de thuisbatterij niet met extra verlies leegloopt in de EV.

### Zelflerend, lokaal en veilig

- **Load Profile 2.0 & Calibration 2.0:** Leert automatisch je **door de accu afdekbare huisbelasting** (afgetopt op `max_discharge_w` over 5 dagdelen, met automatische overgang naar een **24-uurs weekdag/weekend-uurprofiel** na ≥ 7 dagen), een zuivere `away`-vloer (`04:00–07:00` P25), zonne-opbrengst (`pv_factor` plus een optioneel 4-vlaks **NNLS multi-plane** groeimodel op Open-Meteo DNI/DHI), echte **bruikbare accucapaciteit** (`measured_usable_kwh`), **sluipverbruik** los van cyclus-**rendement** (`measured_rte`) en **BMS SoC-drift** bij elke 100%-balancering.
- **Veilig als standaard:** Start altijd in **Shadow Mode (`DRY_RUN=true`)** zonder iets naar de accu te schrijven. Met write-on-change, terugleescontrole, drift circuit breaker, BMS-glitchfilter, hardware stop-SoC, persistente overrides/EV-status in SQLite en piekbewuste 7–14-daagse 100%-celbalancering.
- **Pure API & ingebouwde dashboards:** Draait volledig zelfstandig met `/live` (energiestroom, 10m-grafiek en volledige Calibration 2.0-weergave), `/schedule` (strategische grafiek met schaduwprijs-uitleg en voorspellingsstaart) en Swagger UI (`/docs`).

---

## Modulaire opzet (Core + Adapters)

Alles wat specifiek is voor een merk, land of domoticasysteem staat in een eigen adapter-map onder [`src/venuspilot/adapters/`](../../src/venuspilot/adapters/README.md) (of Docker Compose-profiel onder [`deploy/realtime_meter/`](../../deploy/realtime_meter/README.md)):

| Bouwsteen | Ingebouwde opties | Map & handleiding |
| :--- | :--- | :--- |
| **Thuisbatterij** | `marstek_venus_e3`, `simulator` | [adapters/batteries/](../../src/venuspilot/adapters/batteries/README.md) |
| **Prijzen & tarieven** | `entsoe` (EU A44 + `fallback_type`), `energyzero_nl`, optionele `epex_predictor`-staart (`nl_dynamic_2027`, `fixed`, `passthrough`) | [adapters/prices/](../../src/venuspilot/adapters/prices/README.md) |
| **Zonvoorspelling** | `open_meteo` (hellende GTI + DNI/DHI multi-plane), `none` (geen PV) | [adapters/solar/](../../src/venuspilot/adapters/solar/README.md) |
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
docker compose up -d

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
| `GET /api/live` | Nee | Realtime 1s-meter, afgeleid huisverbruik, `pv_charging`, `curtail_pv_recommended` & RAM-gecachte accu |
| `GET /api/status` | Nee | Batterij, meter, dagtotalen (`today`), Calibration 2.0 & Load Profile 2.0, EV/aanwezigheid, override & `alarms` |
| `GET /api/schedule` | Nee | Actueel strategisch plan (36u–7d, incl. `is_predicted` & schaduwprijs-redenen) + kalibratie/batterij-overzicht |
| `GET /live` | Nee | Zelfstandig realtime energiestroom-, 10m-grafiek- & Calibration 2.0-dashboard |
| `GET /schedule` | Nee | Zelfstandig HTML/SVG-schemadashboard (ook als iframe in domotica) |
| `GET /api/logs` | Ja | Begrensde in-memory & SQLite event-logs met secret-masking |
| `POST /api/ev` | Ja | EV-laadsessie start (`EV_PAUSE` `< 1 s`) / stop (met debounce) |
| `POST /api/pv` | Ja | Optionele live zonne-opwek (`power_w`) of 15m PV-historie backfill (`slots`) |
| `POST /api/state` | Ja | Aanwezigheid thuis (`home` / `away`, met optionele `ttl_hours`) |
| `POST /api/override` | Ja | Tijdelijke handmatige override (`AUTO`, `CHARGE`, `HOLD`, `DISCHARGE`, `EXPORT`, blijft bewaard na herstart) |

---

## Documentatie

- **[Installatie- en configuratiehandleiding (NL)](installation_and_configuration.md):** Stap-voor-stap opzet op elke Docker-host, adapterkeuze, Compose-profielen (incl. `predictor`), Shadow Mode checklist, webhooks en veilig updaten (`scripts/deploy.sh`).
- **[Architectuur & aansturing (NL)](architecture_and_control.md):** Uitleg van de twee snelheden, de LP-optimizer (incl. 2-traps rendement & schaduwprijzen), Load Profile 2.0, Calibration 2.0, hardwareveiligheid en adapters.
- **[Compatibiliteitsmatrix (EN)](../compatibility.md):** Ondersteunde accu's, bronnen, support-tiers en maintainers.
- **[Simulatieverslag & parameterstudie (EN)](../simulation_report.md):** Gekalibreerde Nederlandse 2027-simulatie over 37 scenario's (20 huishouden/accu/PV + 13 gevoeligheidsanalyses + 4 stresstests) en 5 SVG-grafieken (`python scripts/simulate.py`).
- **[Engelstalige hoofddocumentatie](../../README.md) · [Contributing](../../CONTRIBUTING.md) · [Security](../../SECURITY.md) · [Git Workflow](../git_workflow.md)**

Uitgebracht onder de **[MIT-licentie](../../LICENSE)**.
