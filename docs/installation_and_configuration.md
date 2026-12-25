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
| **Dashboards & Hub Integration** | Built-in `/live` & `/schedule` + Pure REST API (`/api/*`) | Standalone Homey SDK 3 app, Home Assistant REST, Node-RED |

---

## 2. Prerequisites & Hardware Preparation

1. **Docker host:** Linux host on your local LAN with Docker Engine + Docker Compose v2 (`docker compose version`) and reliable NTP time sync.
2. **Static LAN IPs (DHCP reservations):** Assign fixed local IPs in your router to your Docker host, battery inverter, smart-meter dongle, and (if used) smart-home hub.
3. **Battery preparation (reference: Marstek Venus E 3.0):**
   - Connect via wired Ethernet (UTP) and verify firmware `V144+` (avoid blind firmware updates afterwards).
   - Set your circuit's **hard power limit** in the official battery app (e.g., `800 W` on a shared domestic circuit).
   - **Netherlands 800 W practice & Marstek app limit warning:** On a shared 16 A domestic circuit, the Dutch 800 W plug-in rule protects against **discharging/feeding back** power that is invisible to the circuit breaker. Asymmetrical grid charging (e.g. `max_charge_w: 1200`, `max_discharge_w: 800`) flows through the breaker normally — **however**, if the official Marstek app only exposes a single combined hardware limit (`800 W` vs. `2500 W`), raising that app limit to `2500 W` removes the hardware-enforced 800 W discharge cap inside the battery itself! Only raise the app limit above 800 W on a dedicated 16 A circuit, or be fully aware that discharge limiting then relies on the virtual/CT meter + VenusPilot.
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

**Precedence contract:** `config/config.yaml` stores functional parameters (location, battery limits, tariffs, solar planes, planner, calibration); `.env` stores runtime flags, secrets, and host overrides. Any non-empty variable in `.env` overrides `config.yaml`. Setting `MARSTEK_HOST=` (empty) explicitly enables **pre-hardware standby** (zero battery polls).

Key variables in `.env`:

- `COMPOSE_PROFILES`:
  - `p1-bridge,astrameter` *(default — virtual CT002/Shelly over UDP)*
  - `p1-bridge,uni-meter` *(alternative virtual meter — see [deploy/realtime_meter/uni-meter/](../deploy/realtime_meter/uni-meter/README.md))*
  - `p1-bridge` *(pre-hardware standby, or physical CT clamp for the 1s loop)*
  - *(empty)* *(standalone `venuspilot` only)*
- `DRY_RUN=true` — **always start in Shadow Mode** (strict boolean: `true`/`false`; typos fail fast on startup).
- `MARSTEK_HOST=` — set your battery's static LAN IP (e.g. `192.168.1.50`), or leave empty for pre-hardware standby.
- `P1_DONGLE_WS_URL=ws://<dongle-ip>/ws` — exact WebSocket URL for the DSMR P1 dongle (e.g. `ws://192.168.1.171/ws`; legacy `HOMEY_DONGLE_WS_URL` is still accepted as fallback).
- `WEBHOOK_SECRET` — generate a random token (`openssl rand -hex 24`). Required before enabling `DRY_RUN=false` (authenticated endpoints fail closed with HTTP `503` in live mode if empty).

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

> **Upgrading from an older flat `config.yaml`?** Legacy top-level `modbus:`, `tariff:`, `pv_planes:`, and `p1_bridge:` blocks remain 100% supported automatically.

### 3.3 Pre-Hardware Standby & Testing Without a Physical Battery

You can deploy VenusPilot **before** your physical battery arrives to collect real smart-meter telemetry, calibrate your household load profile, and inspect live 36-hour schedules:
- **Pre-hardware standby (recommended before delivery):** Set `COMPOSE_PROFILES=p1-bridge` and leave `MARSTEK_HOST=` empty in `.env`. VenusPilot polls your P1 meter, calibrates your load profile, and serves `/live` and `/schedule` with zero battery errors or outage alarms.
- **Virtual battery simulation:** Set `BATTERY_TYPE=simulator` in `.env` to run an in-memory virtual battery locally.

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

# 2. Test battery connectivity & firmware behavior (shows both Gen 3 34002 x0.1% and legacy 32104 SoC)
docker compose run --rm venuspilot python -m venuspilot.cli probe-battery
docker compose run --rm venuspilot python -m venuspilot.cli probe-battery --test-neutral --test-charge-order

# 3. Run a one-shot 36-hour plan on live prices + solar forecast
docker compose run --rm venuspilot python -m venuspilot.cli plan-once --soc 50 --use-db --all
```

> **Why `plan-once` can differ from `/schedule`:** Without `--use-db`, `plan-once` uses cold-start default calibration without SQLite balance history (so soft-balance triggers won't appear). Additionally, `mode_hysteresis_eur` applies only to the active quarter (`t = 0`) using the live previous mode.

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
2. **Dashboards:** Open `http://<host-ip>:8080/live` (real-time energy flow, 10m rolling chart & calibration accuracy) and `http://<host-ip>:8080/schedule` (36h LP schedule) in your browser — both display cleanly with the `SHADOW MODE` badge.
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

### Pushing Live Solar Generation (`POST /api/pv`, Optional)

If you have solar panels and want VenusPilot to calibrate `pv_factor` and daytime load blocks (`morning`/`afternoon`), push live inverter wattage (every 30–60 s) or 15-minute history from your inverter or smart-home hub:

```bash
curl -X POST http://<host-ip>:8080/api/pv \
  -H "Content-Type: application/json" \
  -H "X-API-Key: <YOUR_WEBHOOK_SECRET>" \
  -d '{"power_w": 1450.0}'
```

### Embedding the Dashboards & Monitoring Alarms

- Embed `http://<host-ip>:8080/live` or `http://<host-ip>:8080/schedule` as a Web/iframe card in Homey Dashboard, Home Assistant, or any browser (keep port `8080` strictly on your local LAN or VPN such as Tailscale).
- Poll `GET /api/status` from any smart-home hub (or a dedicated Homey SDK 3 app) to read live telemetry, calibration, and structured `alarms` (`battery_unreachable`, `circuit_breaker_open`, `meter_stale`, `epex_fallback`, `planner_error`).

<details>
<summary><strong>Proxmox / Debian 13 (Trixie) VM Tips (click to expand)</strong></summary>

- **NTP / `timedatectl`:** On minimal Debian 13 VMs, install `dbus` and `systemd-timesyncd` (`sudo apt install -y dbus systemd-timesyncd`) so `timedatectl` works and container clocks stay accurate for 15-minute quarter alignment.
- **`qemu-guest-agent`:** After running `sudo apt install -y qemu-guest-agent`, perform a **cold poweroff** (`sudo poweroff`) and start the VM again from Proxmox (a warm `reboot` does not activate the virtio-serial channel).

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
| `p1-bridge` reports `stale` | Smart-meter dongle unreachable or Local API disabled | Check `P1_DONGLE_WS_URL` (`ws://<ip>/ws`) and `docker compose logs p1-bridge`. |
