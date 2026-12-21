# VenusPilot — Installation & Configuration Guide

> **Language / Taal:** **English** · [Nederlands](nl/installation_and_configuration.md) · [Overview](../README.md) · [Architecture](architecture_and_control.md)

This guide walks you through deploying VenusPilot on **any Linux Docker host** (Raspberry Pi, NAS, Linux VM, mini-PC, or Proxmox) — from choosing your adapters and running pre-flight probes to Shadow Mode verification and daily operation.

> [!NOTE]
> **Regional defaults:** Example tariff rates and price feeds target the **Netherlands** (`energyzero_nl`, 2027 dynamic tariff without net metering). Outside the Netherlands, adjust `location`, `prices.tariff`, and pick or contribute adapters under [`src/venuspilot/adapters/`](../src/venuspilot/adapters/README.md).

---

## 1. Choose Your Stack (Adapters & Compose Profiles)

VenusPilot runs as a single core container (`venuspilot`) plus optional 1-second sidecars selected via `COMPOSE_PROFILES` in `.env`:

| Component | Recommended Default (Reference Stack) | Built-in Alternatives |
| :--- | :--- | :--- |
| **Home Battery** (`battery.type`) | `marstek_venus_e3` (Modbus TCP `:502`) | `simulator` (virtual battery for testing without hardware) |
| **1-Second Meter** (`COMPOSE_PROFILES`) | `p1-bridge,astrameter` (DSMR P1 + virtual CT002/Shelly) | `p1-bridge,uni-meter`, `p1-bridge` (physical CT clamp), or *(empty)* |
| **Prices & Tariff** (`prices.type`) | `energyzero_nl` (`nl_dynamic_2027`) | Tariff models: `nl_dynamic_2027`, `fixed`, `passthrough` |
| **Solar Forecast** (`solar.type`) | `open_meteo` (free, multi-plane) | `none` (no solar panels — zero API calls) |
| **Smart Meter** (`meter.type`) | `p1_bridge_http` | See [adapters/meters/](../src/venuspilot/adapters/meters/README.md) |
| **Smart Home** (`smarthome.type`) | `homey` (Local API + AVD + alerts) | `none` (standalone — built-in `/schedule` + HTTP API) |

---

## 2. Prerequisites & Hardware Preparation

1. **Docker host:** Linux host on your local LAN with Docker Engine + Docker Compose v2 (`docker compose version`) and reliable NTP time sync.
2. **Static LAN IPs (DHCP reservations):** Assign fixed local IPs in your router to your Docker host, battery inverter, smart-meter dongle, and (if used) smart-home hub.
3. **Battery preparation (reference: Marstek Venus E 3.0):**
   - Connect via wired Ethernet (UTP) and verify firmware `V144+` (avoid blind firmware updates afterwards).
   - Set your circuit's **hard power limit** in the official battery app (e.g., `800 W` on a shared domestic circuit).
   - Optional quick win: disable the off-grid backup socket and Bluetooth in the app to reduce standby draw (~8 W vs. ~18 W).
4. **Smart-meter feed (reference: DSMR P1 dongle):** Ensure your P1 dongle exposes a local DSMR stream (e.g., Local API enabled on a Homey Energy Dongle).

---

## 3. Clone & Configure

```bash
git clone https://github.com/gertjangj87-ops/VenusPilot.git
cd VenusPilot

cp .env.example .env
cp config/config.yaml.example config/config.yaml
cp config/astrameter/config.ini.example config/astrameter/config.ini  # only if using AstraMeter
```

### 3.1 Edit `.env` (Credentials, IPs & Profiles)

Key variables to check in `.env`:

- `COMPOSE_PROFILES`:
  - `p1-bridge,astrameter` *(default — virtual CT002/Shelly over UDP)*
  - `p1-bridge,uni-meter` *(alternative virtual meter — see [deploy/realtime_meter/uni-meter/](../deploy/realtime_meter/uni-meter/README.md))*
  - `p1-bridge` or empty *(if you use a physical CT clamp or built-in P1 battery)*
- `DRY_RUN=true` — **always start in Shadow Mode** (full planning and telemetry, zero battery writes).
- `MARSTEK_HOST` / `HOMEY_DONGLE_WS_URL` — your local static IPs.
- `WEBHOOK_SECRET` — generate a random token (`openssl rand -hex 24`). Required before enabling `DRY_RUN=false` (authenticated endpoints fail closed in live mode if empty).
- `HOMEY_BASE_URL`, `HOMEY_API_KEY`, `HOMEY_AVD_DEVICE_ID` — only needed when `smarthome.type: "homey"`.

### 3.2 Edit `config/config.yaml`

Open `config/config.yaml` and review the modular sections:

- **`location`:** Your latitude, longitude, and timezone (`Europe/Amsterdam`).
- **`battery`:** Choose `type` (`marstek_venus_e3` or `simulator`), verify `usable_capacity_kwh`, `max_charge_w`, `max_discharge_w`, and `degradation_eur_per_kwh` (default `0.02` €/kWh discharged).
- **`prices`:** Choose `type` (`energyzero_nl`) and adjust `tariff` constants (`vat_rate`, `buy_markup_eur_kwh`, `energy_tax_eur_kwh`, `sell_bonus_eur_kwh`) to match your utility contract.
- **`solar`:** Set `type: "open_meteo"` and enter one or more roof planes (`kwp`, `tilt`, `azimuth` where `0` = South, `-90` = East, `+90` = West) — or set `type: "none"` if you have no solar panels.
- **`planner`:**
  - `ev_block_grid_charging`: default `false` allows battery co-charging during cheap EV nights (fine for 3-phase or load-balanced chargers). **Set to `true` on a single-phase connection or shared circuit without dynamic EV load-balancing.**
  - `allow_grid_export_arbitrage`: default `true` enables `EXPORT` on genuinely profitable spreads (set `false` for house-only operation).
- **`calibration.load_profile_blocks`:** Five contiguous daily blocks covering `[0, 24)`. Single-person households with low standby (~100 W) should lower `min_w` on the `night` block from `200` to `80`.
- **`smarthome`:** Use `type: "homey"` (with optional `ev_device_id` and Insights IDs) or `type: "none"` for standalone operation.

> **Upgrading from an older flat `config.yaml`?** Legacy top-level `modbus:`, `tariff:`, `pv_planes:`, `p1_bridge:`, and `homey:` blocks remain 100% supported automatically.

---

## 4. Build & Pre-Flight Checks

Build the shared Docker image once:

```bash
docker compose build venuspilot
```

Verify your configured adapters and hardware before starting the 24/7 loop:

```bash
# 1. Confirm registered adapters
docker compose run --rm venuspilot python -m venuspilot.cli list-adapters

# 2. Test battery connectivity & firmware behavior (for Marstek Venus E 3.0)
docker compose run --rm venuspilot python -m venuspilot.cli probe-battery
docker compose run --rm venuspilot python -m venuspilot.cli probe-battery --test-neutral --test-charge-order

# 3. Run a one-shot 36-hour plan on live prices + solar forecast
docker compose run --rm venuspilot python -m venuspilot.cli plan-once --soc 50

# 4. Optional: verify smart-home credentials (when smarthome.type = homey)
docker compose run --rm venuspilot python -m venuspilot.cli probe-smarthome
```

---

## 5. Shadow Mode Verification → Going Live

Start the stack in Shadow Mode (`DRY_RUN=true` in `.env`):

```bash
docker compose up -d
docker compose ps
docker compose logs -f venuspilot
```

Verify these five items over **24–48 hours** before enabling live control:

1. **Health & status:** `curl http://<host-ip>:8080/health` returns HTTP `200` (`status: ok`) and `/api/status` shows plausible battery SoC, AC power, and fresh meter watts.
2. **Schedule dashboard:** Open `http://<host-ip>:8080/schedule` in your browser — price bars, planned modes, reasons, and the `SHADOW MODE` badge display cleanly.
3. **1-second zero-export loop:** Turn on a kettle (~2 kW) and verify the battery (via physical CT or AstraMeter/`uni-meter`) compensates within ~1 second.
4. **Shadow Mode decisions:** Check `docker compose logs venuspilot` around `13:05–13:15` (tomorrow's prices arrive) and verify `[SHADOW MODE]` logs show logical `CHARGE` / `HOLD` / `DISCHARGE` / `EXPORT` transitions with zero hardware errors.
5. **EV webhook (if you have an EV):** Test `POST /api/ev` with `{"charging": true}` and verify `EV_PAUSE` engages immediately, then `{"charging": false}` releases after the 45-second debounce.

### Switching to Live Mode

1. Confirm `WEBHOOK_SECRET` in `.env` is a strong random value (non-empty).
2. Set `DRY_RUN=false` in `.env` (and in `config/config.yaml` under `battery.driver.dry_run` if overridden there).
3. Recreate `venuspilot`:
   ```bash
   docker compose up -d venuspilot
   ```

---

## 6. Smart-Home & EV Integration (Generic HTTP API)

Because VenusPilot's API is vendor-neutral, **any** smart-home system (Home Assistant, Homey, Node-RED, Domoticz, cron scripts) can integrate directly. Explore all endpoints interactively at `http://<host-ip>:8080/docs`.

### Triggering `EV_PAUSE` from Any Automation Platform

```bash
# EV charging started (engages EV_PAUSE in <1 s):
curl -X POST http://<host-ip>:8080/api/ev \
  -H "Content-Type: application/json" \
  -H "X-API-Key: <YOUR_WEBHOOK_SECRET>" \
  -d '{"charging": true}'

# EV charging stopped (releases after 45 s debounce):
curl -X POST http://<host-ip>:8080/api/ev \
  -H "Content-Type: application/json" \
  -H "X-API-Key: <YOUR_WEBHOOK_SECRET>" \
  -d '{"charging": false}'
```

### Manual Override Example

```bash
# Force HOLD, CHARGE, DISCHARGE, EXPORT, or return to AUTO:
curl -X POST http://<host-ip>:8080/api/override \
  -H "Content-Type: application/json" \
  -H "X-API-Key: <YOUR_WEBHOOK_SECRET>" \
  -d '{"mode": "CHARGE", "duration_minutes": 90, "charge_power_w": 800, "target_soc_pct": 90}'
```

### Embedding the Dashboard

Embed `http://<host-ip>:8080/schedule` as a Web/iframe card in Home Assistant, Homey Dashboard, or any browser (keep it on your local LAN or VPN such as Tailscale).

<details>
<summary><strong>Reference Smart-Home Setup: Homey Pro / Self-Hosted (click to expand)</strong></summary>

1. **Create a Local API Key:** Homey Web App → *Settings → API Keys* → create a key with permissions for Devices, Insights, and Logic. Put it in `HOMEY_API_KEY` in `.env`.
2. **Create an Advanced Virtual Device (Device Capabilities app):** Add 7 capabilities matching `smarthome.options.avd_capabilities` in `config.yaml` (`measure_battery`, `measure_power`, `string_mode`, `number_base_load`, `number_pv_factor`, `number_rte`, `number_savings_today`) and copy the device UUID into `HOMEY_AVD_DEVICE_ID`.
3. **Alert Flow:** Create a Flow triggered by *Logic → Webhook `venuspilot_alert` received* and send a push notification containing the webhook `Tag`.
4. **EV Flows:** Trigger two Logic HTTP `POST` requests to `http://<host-ip>:8080/api/ev` with header `X-API-Key: <WEBHOOK_SECRET>` when your EV charger starts (`{"charging": true}`) and stops (`{"charging": false}`). Optionally set `ev_device_id` in `config.yaml` as a polling safety net.
5. **Verify:** Run `docker compose run --rm venuspilot python -m venuspilot.cli probe-smarthome`.

</details>

---

## 7. Daily Operations, Diagnostics & Troubleshooting

```bash
# Weekly performance, savings, calibration (P25/P50/P75), and hardware write counts
docker compose run --rm venuspilot python -m venuspilot.cli report --days 7

# Offline regret analysis: compare your actual results vs. dumb 24/7 and an LP oracle
docker compose run --rm venuspilot python -m venuspilot.cli regret --days 14
docker compose run --rm venuspilot python -m venuspilot.cli regret --days 14 --deg 0.03

# Query bounded logs over HTTP (with automatic secret masking)
curl -H "X-API-Key: <YOUR_WEBHOOK_SECRET>" "http://<host-ip>:8080/api/logs?level=WARNING&limit=50"
```

- **Automated backups:** VenusPilot writes a clean daily SQLite backup at `03:20` local time into `/data/backups/` (7-day retention).
- **Updating safely:** Pull a tagged release (`git fetch --tags && git checkout v0.1.0-rc.3`), rebuild with `docker compose build venuspilot`, and run `docker compose up -d venuspilot`. Because `p1-bridge` and `astrameter` run in separate containers, updating `venuspilot` does not interrupt your 1-second meter loop.

### Quick Troubleshooting

| Symptom | Likely Cause | Fix |
| :--- | :--- | :--- |
| `POST /api/ev` or `/api/override` returns `503` | `DRY_RUN=false` with empty `WEBHOOK_SECRET` | Set a non-empty `WEBHOOK_SECRET` in `.env` and restart `venuspilot`. |
| `probe-battery` times out on Marstek | Wi-Fi instead of wired Ethernet, wrong IP, or another Modbus client connected | Use wired UTP, verify `MARSTEK_HOST`, and ensure only VenusPilot connects to `:502`. |
| `/health` returns `503` right after boot | Normal during the first few seconds while polling initializes | Wait up to 2 minutes; check `docker compose logs venuspilot` if it persists. |
| Battery stays in `HOLD` on sunny peak hours | Expected solar covers demand and price is below the discharge threshold | Inspect `/schedule` to see the exact reason per quarter; calibration adapts over 3–7 days. |
| `p1-bridge` reports `stale` | Smart-meter dongle unreachable or Local API disabled | Check `HOMEY_DONGLE_WS_URL` and `docker compose logs p1-bridge`. |
