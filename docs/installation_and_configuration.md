# VenusPilot: Installation & Configuration Guide

> **Language / Taal:** **English** · [Nederlands](nl/installation_and_configuration.md) · [Overview](../README.md) · [Architecture & Control](architecture_and_control.md)

This guide walks step by step through installing and configuring **VenusPilot**, **`p1-bridge`**, and **AstraMeter** on a Docker host (such as a Proxmox LXC/VM, mini-PC, or NAS), including one-time setup of the **Marstek Venus E 3.0**, the **Homey Energy Dongle**, **Homey Pro / Self-Hosted**, **Shadow Mode** verification, and switching safely to live control.

> [!NOTE]
> **Netherlands focus:** This setup, the default tariffs, the EnergyZero 15-minute EPEX price feed, the DSMR P1 smart-meter pipeline, and all cost/savings figures are built specifically for the **Netherlands**. If you run VenusPilot in another country (such as Belgium or Germany), local tax/VAT rules, export tariffs, grid capacity charges, plug-in power regulations, and wholesale bidding zones differ — so costs, savings, and optimal behavior will differ and require adjusting `config.yaml` (and potentially the price/meter integration).

---

## 1. Prerequisites & Network Layout

### Hardware & Software

- **Home battery:** Marstek Venus E 3.0, **wired via Ethernet/UTP** (Modbus TCP is unreliable or unavailable over Wi-Fi) running firmware **V144 or newer**.
- **Smart meter:** DSMR 4.x / 5.x meter with a **Homey Energy Dongle** (Local API enabled).
- **Docker host:** Linux host (e.g., Proxmox VM or Docker LXC, `linux/amd64` or `linux/arm64`) with Docker Engine and Docker Compose v2 (`docker compose`).
- **Smart home:** Homey Pro (Early 2023+) or Homey Self-Hosted (legacy Homey Pro 2016–2019 is also supported via a configurable webhook path).

### Static IPs & Network Placement (DHCP Reservations)

Assign **static DHCP reservations** in your router to all four devices and keep the Docker host and the Marstek on the **same L2 subnet/VLAN** (required for AstraMeter UDP broadcast discovery):

| Device | Example IP | Ports / Traffic | Notes |
| :--- | :--- | :--- | :--- |
| Homey Pro / Self-Hosted | `192.168.1.10` | TCP `80` (Local API & `/webhook`) | Receives 7 AVD values & alerts; sends EV webhooks |
| Marstek Venus E 3.0 | `192.168.1.50` | TCP `502` (Modbus), UDP (AstraMeter CT002) | Wired UTP; supports only 1 Modbus TCP client at a time |
| Homey Energy Dongle | `192.168.1.60` | TCP `80` (`ws://.../ws`) | 1 Hz raw DSMR telegram stream |
| Docker host (Proxmox) | `192.168.1.20` | TCP `8080` (`venuspilot`), `52500` (`astrameter`), `127.0.0.1:8081` (`p1-bridge`) | `astrameter` uses `network_mode: host` |

> [!IMPORTANT]
> **Single Modbus client:** the Marstek Venus E 3.0 typically allows only one active Modbus TCP connection on port `502`. Disable any other Modbus pollers (such as Home Assistant Modbus integrations or custom scripts) before connecting VenusPilot.

---

## 2. One-Time Marstek Venus E 3.0 Preparation

Configure these settings once in the **Marstek app** before starting the stack:

1. **Connect via Ethernet:** plug in a UTP cable and assign a fixed DHCP lease in your router (e.g., `192.168.1.50`).
2. **Update & freeze firmware:** upgrade once to a stable **V144+** version. Disable automatic updates and avoid blind upgrades afterward—Marstek occasionally alters Modbus register mappings between firmware releases.
3. **Set hardware power limit:**
   - On a **shared 16 A household circuit** (standard plug-in): hard-limit both charge and discharge power in the Marstek app to **`800 W`**.
   - Higher power is safe ONLY on a **dedicated 16 A circuit** (if so, also update `battery.max_charge_w` and `battery.max_discharge_w` in `config.yaml`).
4. **Minimize standby loss (~€ 15–30/year free savings):**
   - Disable the **off-grid / backup outlet** unless actively used.
   - Disable **Bluetooth** once initial onboarding is finished.
5. **Optional — block internet access:** once AstraMeter CT002 pairing and VenusPilot are verified, you may block the Marstek from WAN/internet access in your router for privacy and to prevent unsolicited cloud firmware pushes. Verify afterward that Modbus (`:502`) continues working cleanly.

---

## 3. Preparing the Homey Energy Dongle

1. Open the **Homey app** → select your **Energy Dongle** → **Settings** → **Advanced** → enable **Local API**.
2. Note the dongle's static IP address (e.g., `192.168.1.60`). Its WebSocket URL is `ws://192.168.1.60/ws`.
3. Your smart meter must output DSMR 4.x/5.x telegrams containing total import/export registers `1-0:1.7.0` and `1-0:2.7.0` plus a valid 4-character CRC16 checksum after `!`.

---

## 4. Configuration Files on the Docker Host

Clone the repository onto your Docker host and copy the three example files:

```bash
git clone https://github.com/gertjangj87-ops/VenusPilot.git
cd VenusPilot

cp .env.example .env
cp config/config.yaml.example config/config.yaml
cp config/astrameter/config.ini.example config/astrameter/config.ini
```

### 4.1 Filling Out `.env` (Secrets, IPs & Shadow Mode)

Generate a strong random secret for `WEBHOOK_SECRET`:

```bash
openssl rand -hex 32
```

Edit `.env` with your local values:

```dotenv
TZ=Europe/Amsterdam
LOG_LEVEL=INFO
CONFIG_PATH=/app/config/config.yaml
DB_PATH=/data/venuspilot.db

# Always start in Shadow Mode (zero Modbus writes sent to the Marstek!)
DRY_RUN=true

# Marstek Venus E 3.0 (static IP, wired Ethernet)
MARSTEK_HOST=192.168.1.50
MARSTEK_PORT=502
MARSTEK_UNIT_ID=1

# Homey Energy Dongle Local API
HOMEY_DONGLE_WS_URL=ws://192.168.1.60/ws

# Internal P1-bridge URL (keep as-is for Docker Compose)
P1_BRIDGE_URL=http://p1-bridge:8081/api/p1
P1_STALE_HTTP_MODE=503

# Homey Pro / Self-Hosted Local API (see Section 6 for finding IDs)
HOMEY_BASE_URL=http://192.168.1.10
HOMEY_API_KEY=paste_your_homey_api_key_here
HOMEY_AVD_DEVICE_ID=paste_your_avd_device_uuid_here

# Shared secret for POST /api/ev and POST /api/override (via X-API-Key header)
# REQUIRED when DRY_RUN=false (both endpoints fail closed with HTTP 503 if empty)
WEBHOOK_SECRET=paste_your_openssl_secret_here
```

> [!TIP]
> **Precedence:** values set in `.env` (`DRY_RUN`, `MARSTEK_*`, `HOMEY_*`, `WEBHOOK_SECRET`, `P1_*`, `DB_PATH`, `LOG_LEVEL`) always override the corresponding fields in `config/config.yaml`. Keep all API keys and secrets in `.env` (which is `.gitignore`d).

### 4.2 Tailoring `config/config.yaml` to Your Home

Review each section in `config/config.yaml`:

#### Location & Solar Roof Planes (`location`, `pv_planes`)

- Set your `latitude` and `longitude` (2 decimal places is plenty for Open-Meteo).
- Open-Meteo uses the following **azimuth convention**:
  - `0` = South
  - `-90` = East
  - `+90` = West
  - `±180` = North
- Single roof plane facing South-West (`+45°`), `35°` tilt, `4.2 kWp`:
  ```yaml
  pv_planes:
    - name: "main_roof"
      kwp: 4.2
      tilt: 35.0
      azimuth: 45.0
  ```
- **East/West split array** (two planes):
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
- **No solar panels?** Set `kwp: 0.0`.

#### Battery & Degradation (`battery`)

- `nominal_capacity_kwh: 5.12` and `usable_capacity_kwh: 4.70` (across `min_soc_pct: 12.0` to `max_soc_pct: 100.0`) match the Marstek Venus E 3.0 at `800 W`. Adjust only if operating at a higher power limit (at 2,500 W usable capacity drops to roughly `4.2 kWh`).
- `max_charge_w: 800` and `max_discharge_w: 800` are configured separately (`50 W` steps).
- `degradation_eur_per_kwh: 0.02` is the default wear cost per *discharged* kWh (calendar-life-oriented for LFP at ~200–300 cycles/yr). Combined with `min_arbitrage_margin_eur: 0.01`, grid arbitrage requires a `€ 0.0325/kWh` buffer above pure RTE compensation (`€ 0.03/kWh` on `EXPORT`). After a few weeks of live data, run `cli.py regret --days 14 --deg 0.03` or `--deg 0.06` to compare tighter hurdles on your own history.

#### 2027 Dynamic Tariffs (`tariff`)

Pre-configured for Zonneplan 2027 (post-net-metering):

```yaml
tariff:
  vat_rate: 0.21
  buy_markup_eur_kwh: 0.0200    # Purchasing markup incl. VAT
  energy_tax_eur_kwh: 0.1065    # Energy tax incl. VAT (verify final 2027 rate in January!)
  sell_bonus_eur_kwh: 0.0200    # Export bonus on top of bare EPEX
```

If you use another Dutch dynamic utility (e.g., Tibber, ANWB, Frank Energie), update `buy_markup_eur_kwh` and `sell_bonus_eur_kwh` to match your contract (both `buy_markup` and `energy_tax` are **inclusive of VAT**). Outside the Netherlands, note that the built-in EPEX fetcher queries the Dutch bidding zone (EnergyZero NL) and the LP does not model country-specific mechanisms such as Belgian peak capacity tariffs (*capaciteitstarief*) or German fixed EEG feed-in rates.

#### Planner & EV Safety (`planner`)

- **`ev_block_grid_charging` (important electrical safety setting):**
  - `false` (default): during cheap overnight EV sessions, the home battery may still grid-charge at `800 W` (~3.5 A) while discharging into the car remains blocked (`EV_PAUSE`). Suitable for **3-phase connections** or EV chargers with **dynamic load-balancing**.
  - `true`: blocks grid charging as well (`EV_PAUSE`) whenever the EV is charging. **Set this to `true` on a single-phase connection or shared circuit without dynamic load-balancing** to avoid overloading your main breaker.
- Keep `min_arbitrage_margin_eur: 0.01`, `allow_grid_export_arbitrage: true`, `mode_hysteresis_eur: 0.015`, `min_charge_block_quarters: 2`, `ev_release_debounce_s: 45`, and `ev_max_pause_hours: 12.0` at their defaults initially. (Set `allow_grid_export_arbitrage: false` if you never want Force Discharge `EXPORT` to feed back into the grid.)

#### Five Daily Load Blocks (`calibration.load_profile_blocks`)

The five defaults (`night`, `morning`, `afternoon`, `evening_peak`, `late_evening`) cover `00–07`, `07–12`, `12–17`, `17–21`, and `21–24`, calibrated daily using recency-weighted `P25`/`P50`/`P75` quantiles (`load_profile_recency_half_life_days: 5.0`, Tukey trimean for LP load, `P75` for Pass 2 PV unmasking). You can adjust hours and `default_w`/`min_w`/`max_w` as long as the blocks cover `[0, 24)` contiguously with no gaps or overlaps.

#### Homey & Optional Sensors (`homey`)

- `homey_power_invert_sign`: default `false` (`+` charging / `-` discharging). Set to `true` if you prefer `+` discharging / `-` charging on your Homey AVD (useful for Homey Energy).
- **Strongly recommended:** configure `homey.ev_device_id` (and `ev_power_capability: "measure_power"`) if your EV charger is in Homey. VenusPilot then polls it as a safety net (`180 s` idle / `600 s` during `EV_PAUSE`) in case an EV webhook is missed during a Homey reboot.
- **Optional but helpful for `pv_factor`:** configure `homey.insights.grid_power_uri`/`grid_power_id` (smart meter), `pv_power_uri`/`pv_power_id` (solar inverter 7d Insights), and/or `pv_live_device_id` (inverter live Watt capability). See [Section 6](#6-setting-up-homey-pro--self-hosted) for how to locate these IDs.

### 4.3 Verifying `config/astrameter/config.ini`

The default `config/astrameter/config.ini` pairs directly with `p1-bridge`:

```ini
[GENERAL]
DEVICE_TYPE = ct002
THROTTLE_INTERVAL = 0
DASHBOARD_ALLOW_WRITE = False

[JSON_HTTP]
URL = http://127.0.0.1:8081/api/p1
JSON_PATHS = $.power_w
```

- `DEVICE_TYPE = ct002` is recommended for the Marstek Venus E 3.0 (alternative: `shellypro3em`).
- `DASHBOARD_ALLOW_WRITE = False` prevents unauthenticated configuration edits on the AstraMeter web UI (`:52500` on host network).
- **Tip:** once verified, pin `ghcr.io/tomquist/astrameter` in `docker-compose.yml` to a fixed tag or image digest instead of `:latest`.

---

## 5. Building the Image & Running Pre-Flight Checks

First build the shared `venuspilot:local` image (this takes a few minutes while SciPy and NumPy install from hash-verified `requirements.lock`):

```bash
docker compose build p1-bridge
```

> [!NOTE]
> In `docker-compose.yml`, only `p1-bridge` defines `build: .` with `image: venuspilot:local`, and `venuspilot` reuses that image. Always run `docker compose build p1-bridge` before running `docker compose run --rm venuspilot ...`.

### 5.1 Testing Modbus TCP (`probe-modbus`)

Start with a strictly **read-only** register check against the Marstek:

```bash
docker compose run --rm venuspilot python -m venuspilot.cli probe-modbus
```

Verify three things in the output:
1. **Connectivity & SoC:** `32100 Battery Voltage` (~50–54 V), `32104 SoC`, and `32200 AC Voltage` (~230 V) read cleanly.
2. **Sign of `32202-32203 AC Power`:** must be **positive (`+`)** while charging and **negative (`-`)** while discharging. If your firmware reports the opposite sign, set `modbus.ac_power_invert_sign: true` in `config/config.yaml`.
3. **Energy counter scale (`33000-33003`):** compare `x0.01` vs `x0.1` against the cumulative kWh shown in the Marstek app (default `0.01` kWh/unit).

Next, run the two short live firmware probes (the CLI restores all original registers automatically afterward):

```bash
docker compose run --rm venuspilot python -m venuspilot.cli probe-modbus --test-neutral --test-charge-order
```

- **`--test-neutral` result:**
  - `RESULT: OK -> use neutral_strategy: max_discharge_zero` → keep default `neutral_strategy: "max_discharge_zero"` (preferred: blocks discharging while still absorbing unexpected solar surplus).
  - `RESULT: 44003=0 appears ignored` → set `modbus.neutral_strategy: "force_standby"` in `config/config.yaml`.
- **`--test-charge-order` result:**
  - `Test A passed` → keep `modbus.enable_rs485_before_force_mode: true`.
  - `Test B passed` → set `modbus.enable_rs485_before_force_mode: false` in `config/config.yaml`.

### 5.2 Testing Live Price & Solar Planning (`plan-once`)

Verify EnergyZero 15m EPEX prices, Open-Meteo GTI, and the LP solver:

```bash
docker compose run --rm venuspilot python -m venuspilot.cli plan-once --soc 50
```

You should see the active quarter count, `tomorrow=True/False`, `v_end`, and the first 32 planned slots with mode and reason.

### 5.3 Testing Homey Local API (`probe-homey`)

Once you have created your Homey API Key and AVD (see Section 6), run the read-only probe:

```bash
docker compose run --rm venuspilot python -m venuspilot.cli probe-homey
```

All 7 AVD capabilities must print `OK` (and any configured Insights log should report the number of retrieved quarters).

---

## 6. Setting Up Homey Pro / Self-Hosted

### 6.1 Creating a Homey Local API Key

1. Open the **Homey Web App** (`https://my.homey.app`) → **Settings** (gear icon) → **API Keys** → **New API Key**.
2. Name it (e.g., `VenusPilot`) and grant permissions for **Devices (read & control)** and **Insights (read)** (if using Insights).
3. Copy the key into `HOMEY_API_KEY` in `.env`.

### 6.2 Creating the 7-Field Advanced Virtual Device (AVD)

1. Install the community app **Device Capabilities** from the Homey App Store.
2. Add a new device → **Device Capabilities** → **Advanced Virtual Device** (e.g., `VenusPilot Battery`).
3. Create these **7 fields** and verify their exact **Capability IDs** match `homey.avd_capabilities` in `config/config.yaml`:

| # | Display Label (example) | Field Type in Device Capabilities | Default Capability ID (`config.yaml`) | Unit | Meaning |
| :---: | :--- | :--- | :--- | :--- | :--- |
| 1 | Battery SoC | Battery / Number | `measure_battery` | `%` | Filtered SoC (`0–100`) |
| 2 | Battery Power | Power / Number | `measure_power` | `W` | `+` charging / `-` discharging (invertible via `homey_power_invert_sign`) |
| 3 | Mode | Text | `string_mode` | — | E.g., `DISCHARGE`, `HOLD`, `CHARGE`, `EV_PAUSE` (or `SHADOW: ...`) |
| 4 | Night Base Load | Number | `number_base_load` | `W` | Calibrated `night` block load |
| 5 | PV Factor | Number | `number_pv_factor` | — | Physical PV yield factor (`0.50–1.30`) |
| 6 | Measured RTE | Number | `number_rte` | `%` | Round-trip efficiency (`74.0–86.0`) |
| 7 | Savings Today | Number | `number_savings_today` | `€` | Gross bill savings today so far |

> [!TIP]
> **Finding exact Device UUIDs and Capability IDs:** open [Homey Developer Tools](https://tools.developer.homey.app/tools/devices), locate your new AVD, copy its `id` (UUID) into `HOMEY_AVD_DEVICE_ID` in `.env`, and inspect `capabilitiesObj` for the exact keys (Device Capabilities may generate IDs like `measure_number.base_load`—copy the exact keys into `config/config.yaml` under `homey.avd_capabilities`). Use the same page to find your EV charger UUID (`ev_device_id`), PV inverter UUID (`pv_live_device_id`), and **Tools → Insights** for the exact Insights URI (`homey:device:<uuid>`) and log ID (`measure_power`).

### 6.3 Creating Homey Flows

#### Flow 1 — EV Charger to VenusPilot (`POST /api/ev`)

Create an Advanced Flow (or two standard Flows) using the Logic card **Make a web request**:

- **WHEN EV charger starts charging** *(e.g., charging status active or power > 500 W)*:
  - **Method:** `POST`
  - **URL:** `http://<docker-host-ip>:8080/api/ev`
  - **Headers:**
    ```text
    Content-Type: application/json
    X-API-Key: <your WEBHOOK_SECRET from .env>
    ```
  - **Body:**
    ```json
    {"charging": true}
    ```
  - *Effect:* VenusPilot switches to `EV_PAUSE` in `< 1 s`.

- **WHEN EV charger stops charging:**
  - **Method:** `POST`
  - **URL:** `http://<docker-host-ip>:8080/api/ev`
  - **Headers:** same `Content-Type` and `X-API-Key` header.
  - **Body:**
    ```json
    {"charging": false}
    ```
  - *Effect:* releases back to the normal plan after the `45 s` debounce (persisted across restarts).

> [!CAUTION]
> Always authenticate via the **`X-API-Key`** HTTP header. Query parameters like `?token=...` are deliberately rejected with HTTP `401` so secrets never leak into logs or browser history.

#### Flow 2 — Push Alerts on Faults (`venuspilot_alert`)

On faults (Modbus offline > 180 s, drift circuit breaker open, P1 stale > 60 s, empty EPEX cache, 12 h EV timeout), VenusPilot sends a `GET` request to:

```text
http://<homey-ip>/webhook?event=venuspilot_alert&tag=<message>
```

Create one simple Flow in Homey:
- **WHEN:** Logic → **Webhook `venuspilot_alert` has been received**
- **THEN:** Timeline / Push notification → send notification containing the local **`Tag`** token.

*(Using a legacy Homey Pro 2016–2019? Set `HOMEY_WEBHOOK_PATH=/api/manager/logic/webhook/{event}` in `.env`.)*

#### Flow / Widget 3 — Homey Dashboard 36-Hour Schedule (`/schedule`)

1. Open **Homey Dashboard** → add a **Web widget** (iframe).
2. Set URL to `http://<docker-host-ip>:8080/schedule`.
3. The widget refreshes every 60 s in a single HTTP request, showing price bars, expected SoC curve, 5-block load profile, balancing status, and active warning badges.
4. *Network note:* this is a local LAN HTTP URL (works on LAN or via Tailscale/VPN). If you open Homey Dashboard over `https://`, browsers may block an `http://` iframe (*mixed content*); in that case place a local HTTPS reverse proxy in front of port `8080` or view `/schedule` directly on LAN/Tailscale.

---

## 7. Starting Up, Pairing AstraMeter & Verifying Shadow Mode

### 7.1 Starting the Stack

Confirm `DRY_RUN=true` in `.env` and start all three containers:

```bash
docker compose up -d
docker compose ps
```

Check every service:

```bash
# 1. p1-bridge (on the Docker host itself; 127.0.0.1 is intentionally loopback-only)
curl -s http://127.0.0.1:8081/health
curl -s http://127.0.0.1:8081/api/p1

# 2. VenusPilot health & status
curl -s http://127.0.0.1:8080/health
curl -s http://127.0.0.1:8080/api/status
```

- Open `http://<docker-host-ip>:52500`: you should see live wattages from `p1-bridge` on the **AstraMeter** dashboard (read-only thanks to `DASHBOARD_ALLOW_WRITE = False`).
- Open `http://<docker-host-ip>:8080/schedule`: verify the `SHADOW MODE` badge and 36-hour schedule.
- Open `http://<docker-host-ip>:8080/docs`: interactive Swagger UI for inspecting and testing all endpoints (click **Authorize** and enter your `WEBHOOK_SECRET` for `GET /api/logs`, `POST /api/ev`, and `POST /api/override`).

### 7.2 Pairing the Virtual CT002 in the Marstek App

1. Open the **Marstek app** → select your Venus E 3.0 → **Add Smart Meter / CT** → choose **CT002** (or Shelly Pro 3EM if configured in `config.ini`).
2. The Marstek discovers AstraMeter automatically via UDP broadcast.
3. Set the Marstek work mode to **Self-Consumption (Anti-feed)**.
4. Test with a kettle (~2,000 W): within `~0.6–1.0 s`, the Marstek should ramp up to `800 W` discharge (or charge immediately on solar surplus).

### 7.3 Verifying `P1_STALE_HTTP_MODE` (Important Safety Test)

During Shadow Mode, unplug the Homey Energy Dongle for ~30 seconds (or reboot it):
1. After `15 s`, `p1-bridge` returns HTTP `503` on `/api/p1` and logs a `STALE` warning.
2. Observe AstraMeter (`:52500`) and the Marstek:
   - Does AstraMeter stop sending the frozen wattage (Marstek drops to ~0 W)? → Keep `P1_STALE_HTTP_MODE=503`.
   - Does AstraMeter keep repeating the stale reading on HTTP `503`? → Set `P1_STALE_HTTP_MODE=zero` in `.env` and restart only `p1-bridge` (`docker compose up -d p1-bridge`).
3. After `60 s`, Homey should receive a `P1 bridge stale` alert, followed by a recovery alert once the dongle reconnects.

### 7.4 Shadow Mode Acceptance Checklist (Minimum 48 h, Ideally 7–14 Days)

Watch logs via `docker compose logs -f venuspilot` and check off every item before going live:

- [ ] **EPEX validation:** logs report `96` quarters per normal day with no unexplained warnings.
- [ ] **13:05 CET horizon jump:** around 13:05–13:15, `=== HORIZON-JUMP SNAPSHOT (tomorrow prices available) ===` logs `BEFORE` (~44q) and `AFTER` (~140q) cleanly.
- [ ] **Quiet Modbus logs:** `[SHADOW MODE]` logs only on genuine mode or setpoint changes (no 30s spam) and `modbus_writes == 0`.
- [ ] **EV flow tested:** starting the EV triggers `EV_PAUSE` in `< 1 s`; stopping releases cleanly after `45 s`.
- [ ] **Homey AVD:** all 7 fields update every minute (mode displays `SHADOW: ...`) with no startup `0%` SoC dip.
- [ ] **Nightly jobs (day 2+):** `03:10` (Insights sync), `03:15` (calibration + `daily_summary`), and `03:20` (SQLite backup under `/data/backups/`) complete without errors.
- [ ] **Report & regret reviewed:** after several days, run `cli.py report --days 7` and `cli.py regret --days 7` to confirm the planned modes and 5-block load profile align sensibly with your household.

---

## 8. Going Live (`DRY_RUN=false`) & Day-to-Day Operations

### 8.1 Switching to Live Control

1. Double-check that `WEBHOOK_SECRET` in `.env` is non-empty (in live mode, `/api/ev` and `/api/override` fail closed with HTTP `503` if empty).
2. Edit `.env`:
   ```dotenv
   DRY_RUN=false
   ```
3. Restart **only** `venuspilot` (`p1-bridge` and `astrameter` keep running uninterrupted):
   ```bash
   docker compose up -d venuspilot
   docker compose logs -f venuspilot
   ```
4. Verify the first Modbus mode application succeeds with read-back verification and the `SHADOW MODE` badge disappears from `/schedule`.

### 8.2 Manual Overrides (`POST /api/override`)

To temporarily override the planner (for example, force-charging for 2 hours ahead of a storm or holding charge), call `POST /api/override` with `X-API-Key`:

```bash
# Force-charge at 800 W up to 95% SoC for 2 hours
curl -X POST http://<docker-host-ip>:8080/api/override \
  -H "Content-Type: application/json" \
  -H "X-API-Key: <WEBHOOK_SECRET>" \
  -d '{"mode": "CHARGE", "duration_minutes": 120, "charge_power_w": 800, "target_soc_pct": 95}'

# Hold battery (no discharging, still absorbs PV surplus) for 60 minutes
curl -X POST http://<docker-host-ip>:8080/api/override \
  -H "Content-Type: application/json" \
  -H "X-API-Key: <WEBHOOK_SECRET>" \
  -d '{"mode": "HOLD", "duration_minutes": 60}'

# Return immediately to automatic LP planning
curl -X POST http://<docker-host-ip>:8080/api/override \
  -H "Content-Type: application/json" \
  -H "X-API-Key: <WEBHOOK_SECRET>" \
  -d '{"mode": "AUTO"}'
```

- While EV charging is active with `ev_block_grid_charging: true`, `mode: "CHARGE"` is rejected with HTTP `409 Conflict` to protect your main fuse. Pass `"force": true` only if you are certain your electrical connection supports both loads.
- `mode: "EV_PAUSE"` and `mode: "CHARGE"` with `charge_power_w: 0` return HTTP `422`.

### 8.3 Reporting, Regret Analysis & Upgrades

```bash
# Query recent warnings, errors, and milestone events via HTTP API (secret-masked)
curl -s -H "X-API-Key: <WEBHOOK_SECRET>" "http://<docker-host-ip>:8080/api/logs?source=all&level=INFO&limit=50"

# Weekly operational report (gross/net savings, Modbus writes, BMS glitches, P1 stale, calibration)
docker compose run --rm venuspilot python -m venuspilot.cli report --days 7

# Offline regret analysis (compares real data against dumb 24/7 and perfect-foresight LP oracle)
docker compose run --rm venuspilot python -m venuspilot.cli regret --days 14
docker compose run --rm venuspilot python -m venuspilot.cli regret --days 14 --deg 0.03

# Upgrading after git pull (rebuilds shared image and restarts cleanly without data loss)
git pull
docker compose build p1-bridge
docker compose up -d
```

### 8.4 Backups & Restore Procedure

VenusPilot creates an atomic SQLite backup every night at `03:20` local inside the Docker volume at `/data/backups/venuspilot-YYYY-MM-DD.db` (default 7-day retention).

**Inspecting or copying a backup to the host:**

```bash
docker compose exec venuspilot ls -lh /data/backups/
docker compose cp venuspilot:/data/backups/venuspilot-2027-01-15.db ./venuspilot-backup.db
```

**Restoring a backup (safe WAL procedure):**

```bash
# 1. Stop venuspilot (p1-bridge and astrameter stay online!)
docker compose stop venuspilot

# 2. Replace venuspilot.db AND remove stale -wal/-shm files atomically
docker compose run --rm venuspilot sh -c \
  'rm -f /data/venuspilot.db-wal /data/venuspilot.db-shm && cp /data/backups/venuspilot-2027-01-15.db /data/venuspilot.db'

# 3. Start venuspilot again
docker compose up -d venuspilot
```

---

## 9. Troubleshooting

| Symptom | Likely Cause | Fix |
| :--- | :--- | :--- |
| **`POST /api/ev` or `/api/override` returns HTTP `503`** | `DRY_RUN=false` while `WEBHOOK_SECRET` is empty in `.env`. | Set a strong `WEBHOOK_SECRET` in `.env` and restart `venuspilot`. |
| **`POST /api/ev` returns HTTP `401`** | Wrong key, missing `X-API-Key` header, or legacy `?token=` query parameter used. | Pass the secret strictly via the `X-API-Key: <secret>` HTTP header. |
| **`POST /api/override` returns HTTP `409 Conflict`** | `mode: "CHARGE"` requested while `ev_charging == true` and `ev_block_grid_charging == true`. | Wait for EV charging to finish, or explicitly pass `"force": true` if your main breaker allows it. |
| **Marstek does not discover virtual CT002** | `astrameter` is not using `network_mode: host`, or Marstek is on a different VLAN/subnet (blocking UDP broadcast). | Verify `network_mode: host` in `docker-compose.yml`, place both on the same L2 subnet, and allow UDP in the host firewall. |
| **`probe-modbus` times out or refuses connection** | Wrong IP, Wi-Fi instead of wired UTP, firmware `< V144`, or another Modbus client holds the single TCP slot. | Connect via UTP, upgrade to V144+, stop other Modbus pollers (e.g., HA), and power-cycle the Marstek if wedged. |
| **`44003 = 0` does not stop discharging during `--test-neutral`** | Specific firmware version ignores `44003` in Self-Consumption mode. | Set `modbus.neutral_strategy: "force_standby"` in `config/config.yaml`. |
| **Charge/discharge power sign looks inverted** | Firmware reports `32202-32203` with opposite sign, or Homey Energy expects `+` = discharging. | Set `modbus.ac_power_invert_sign: true` if `probe-modbus` shows inverted sign; set `homey.homey_power_invert_sign: true` for Homey AVD display only. |
| **Badge `Modbus Circuit Breaker OPEN`** | 3 consecutive read-backs failed on the same command (e.g., BMS protection or firmware glitch). | Check `docker compose logs venuspilot` and the Marstek app. The breaker auto-probes after 60 min, or resets immediately on a new mode / `POST /api/override`. |
| **`p1-bridge` stays `stale` (`HTTP 503`)** | Local API disabled on Homey Energy Dongle, wrong IP, or meter omits `1-0:1.7.0`/`2.7.0` or valid CRC16. | Inspect `docker compose logs p1-bridge` and verify the Local API toggle in the Homey app. |
| **`probe-homey` reports `MISSING on AVD!`** | Capability ID created by Homey Device Capabilities differs from `config.yaml`. | Look up exact capability keys in `tools.developer.homey.app` and update `homey.avd_capabilities`. |
| **Homey Dashboard shows blank `/schedule` iframe** | Mixed content (`https://` dashboard embedding an `http://` LAN iframe) or viewing outside LAN/Tailscale. | View on LAN/Tailscale or serve `/schedule` behind a local HTTPS reverse proxy. |
