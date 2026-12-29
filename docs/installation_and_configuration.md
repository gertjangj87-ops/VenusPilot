# VenusPilot — Installation & Configuration Guide

> **Language / Taal:** **English** · [Nederlands](nl/installation_and_configuration.md) · [Overview](../README.md) · [Architecture](architecture_and_control.md)

This guide walks you through deploying VenusPilot on **any Linux Docker host** (Raspberry Pi, NAS, Linux VM, mini-PC, or Proxmox) — from choosing your adapters and running pre-flight probes to Shadow Mode verification, live operation, and safe updates.

> [!NOTE]
> **Regional defaults:** Example tariff rates target the **Netherlands** (2027 dynamic tariff without net metering). Outside the Netherlands, adjust `location`, `prices` (`entsoe` supports most European bidding zones), and `prices.tariff` to match your local market.

---

## 1. Choose Your Stack (Adapters & Compose Profiles)

VenusPilot runs as a single core container (`venuspilot`) plus optional sidecars selected via `COMPOSE_PROFILES` in `.env`:

| Component | Recommended Default | Built-in Alternatives |
| :--- | :--- | :--- |
| **Home Battery** (`battery.type`) | `marstek_venus_e3` (Modbus TCP `:502`) | `simulator` (full virtual battery for testing without hardware) |
| **1-Second Meter** (`COMPOSE_PROFILES`) | `p1-bridge,astrameter` (DSMR P1 + virtual CT002/Shelly) | `p1-bridge,uni-meter`, `p1-bridge` (physical CT clamp or simulator), or *(empty)* |
| **Prices & Tariff** (`prices.type`) | `entsoe` (pan-EU A44, `fallback_type: energyzero_nl`) or `energyzero_nl` (zero-config NL) | Tariff models: `nl_dynamic_2027`, `fixed`, `passthrough` |
| **ML Forecast Tail** (`COMPOSE_PROFILES`) | Optional `...,predictor` (`b3nn0/EpexPredictor`, recommended `72h`) | Omit `predictor` for official day-ahead only (up to 36h) |
| **Solar Forecast** (`solar.type`) | `open_meteo` (free, multi-plane + DNI/DHI) | `none` (no solar panels — zero API calls) |
| **Smart Meter** (`meter.type`) | `p1_bridge_http` | See [adapters/meters/](../src/venuspilot/adapters/meters/README.md) |
| **Dashboards & Hub Integration** | Built-in `/live` & `/schedule` + Pure REST API (`/api/*`) | Standalone Homey SDK 3 app, Home Assistant REST, Node-RED |

---

## 2. Prerequisites & Hardware Preparation

1. **Docker host:** Linux host on your local LAN with Docker Engine + Docker Compose v2 (`docker compose version`) and reliable NTP time sync.
   - *RAM recommendation:* `1 GB` is plenty for `venuspilot + p1-bridge + astrameter`; allocate **`3–4 GB` RAM** if you also enable the optional `predictor` (`EpexPredictor`) sidecar.
2. **Static LAN IPs (DHCP reservations):** Assign fixed local IPs in your router to your Docker host, battery inverter, smart-meter dongle, and (if used) smart-home hub.
3. **Battery preparation (reference: Marstek Venus E 3.0):**
   - Connect via wired Ethernet (UTP) and verify firmware `V144+` (`V146`/`V148` are field-verified; avoid blind firmware updates).
   - Set your circuit's **hard power limit** in the official battery app (e.g. `800 W` on a shared domestic circuit).
   - **Netherlands 800 W practice & Marstek app limit warning:** On a shared 16 A domestic circuit, the Dutch 800 W plug-in rule protects against **discharging/feeding back** power that is invisible to the circuit breaker. Asymmetrical grid charging (e.g. `max_charge_w: 2500`, `max_discharge_w: 800` or `1200`) flows through the breaker normally — **however**, if the official Marstek app only exposes one combined hardware limit (`800 W` vs. `2500 W`), raising that app limit removes the hardware-enforced 800 W discharge cap inside the battery itself. Only raise the app limit above 800 W on a dedicated 16 A circuit, or be aware that discharge limiting then relies on the virtual/CT meter + VenusPilot.
   - Optional quick win: disable the off-grid backup socket and Bluetooth in the app to cut standby draw (~8–10 W vs. ~18 W).
4. **Smart-meter feed (reference: DSMR P1 dongle):** Ensure your P1 dongle exposes a local DSMR stream (e.g. Local API enabled on a Homey Energy Dongle).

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
  - `p1-bridge,astrameter` *(default for Marstek without physical CT)*
  - `p1-bridge,astrameter,predictor` *(adds local `EpexPredictor` 72h–7d ML forecast tail)*
  - `p1-bridge,uni-meter` *(alternative virtual meter — see [deploy/realtime_meter/uni-meter/](../deploy/realtime_meter/uni-meter/README.md))*
  - `p1-bridge` *(Shadow/Simulator Mode without physical battery, pre-hardware standby, or physical CT clamp)*
  - `p1-bridge,predictor` *(Shadow/Simulator Mode + `EpexPredictor`)*
- `DRY_RUN=true` — **always start in Shadow Mode** (strict boolean: `true`/`false`; typos fail fast on startup).
- `MARSTEK_HOST=` — set your battery's static LAN IP (e.g. `192.168.1.50`), or leave empty for pre-hardware standby.
- `P1_DONGLE_WS_URL=ws://<dongle-ip>/ws` — exact WebSocket URL for the DSMR P1 dongle.
- `ENTSOE_API_KEY=` — optional free ENTSO-E Transparency Platform token (required only if using `prices.type: entsoe`).
- `WEBHOOK_SECRET` — generate a random token (`openssl rand -hex 24`). Required before enabling `DRY_RUN=false` (authenticated endpoints fail closed with HTTP `503` in live mode if empty).

### 3.2 Edit `config/config.yaml`

Open `config/config.yaml` and review the modular sections:

- **`location`:** Your latitude, longitude, and timezone (`Europe/Amsterdam`).
- **`battery`:**
  - `type`: `marstek_venus_e3` or `simulator`.
  - Recommended Marstek Venus E 3.0 window: `min_soc_pct: 15.0`, `max_soc_pct: 100.0`, `usable_capacity_kwh: 4.10` (leaves a healthy ~14h standby buffer above the 12% BMS cutoff; Calibration 2.0 refines `measured_usable_kwh` automatically).
  - Power & optional 2-tier efficiency: set `max_charge_w`, `max_discharge_w`, plus optional `charge_low_tier_w` / `discharge_low_tier_w` (e.g. `1500 W`) and `*_high_tier_rte_penalty` (e.g. `0.03`). Set penalty to `0.0` (or `low_tier_w >= max_w`) for single-tier operation.
  - `degradation_eur_per_kwh`: default `0.02` €/kWh discharged.
- **`prices`:**
  - `type`: `entsoe` (pan-EU official A44 with `bidding_zone: "NL"` and `fallback_type: "energyzero_nl"`) or `energyzero_nl` (zero-config NL).
  - `forecast`: set `enabled: true`, `type: "epex_predictor"`, `horizon_hours: 72`, `uncertainty_eur_kwh: 0.0` when using the `predictor` Compose profile.
  - `tariff`: adjust `vat_rate`, `buy_markup_eur_kwh`, `energy_tax_eur_kwh`, `sell_bonus_eur_kwh`, and optional `sell_bonus_multiplier` (applied only when `spot > 0`) to match your utility contract.
- **`solar`:** Set `type: "open_meteo"` and enter one or more roof planes (`kwp`, `tilt`, `azimuth` where `0` = South, `-90` = East, `+90` = West) — or set `type: "none"` if you have no solar panels.
- **`planner`:**
  - `ev_block_grid_charging`: default `false` allows battery co-charging during cheap EV nights (fine for 3-phase or load-balanced chargers). **Set to `true` on a single-phase connection or shared circuit without dynamic EV load-balancing.**
  - `ev_lookahead_quarters`: default `8` (2h lookahead during active EV charging).
  - `allow_grid_export_arbitrage`: default `true` enables `EXPORT` on genuinely profitable spreads (set `false` for house-only operation).
- **`calibration`:**
  - `pv_multiplane_enabled`: default `true` (shadow-validates a 4-plane NNLS solar model on Open-Meteo DNI/DHI before blending).
  - `load_profile_blocks`: five contiguous daily blocks covering `[0, 24)` (automatically upgrades to a smoothed 24-hour weekday/weekend profile after ≥ 7 days). Single-person households with low standby (~100 W) can lower `min_w` on `night` to `80`.
- **AstraMeter low-load threshold (optional):** In `config/astrameter/config.ini`, set `MIN_DISCHARGE_POWER = 60` and `MIN_POWER_HYSTERESIS = 30` (keep `MIN_CHARGE_POWER = 0`) to avoid inefficient ultra-low discharge without blocking PV surplus absorption.

### 3.3 Pre-Hardware Standby & Simulator Mode

You can run VenusPilot **before** your physical battery arrives to collect real smart-meter telemetry, calibrate your household load profile, and inspect live schedules:
- **Pre-hardware standby:** Set `COMPOSE_PROFILES=p1-bridge` and leave `MARSTEK_HOST=` empty in `.env` (zero battery polls or outage alarms).
- **Full virtual battery (`simulator`):** Set `COMPOSE_PROFILES=p1-bridge` (or `p1-bridge,predictor`) and `BATTERY_TYPE=simulator` in `.env` to simulate charging, discharging, SoC, and daily savings against your real P1 meter and live prices.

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

# 2. Test battery connectivity & firmware behavior (Gen 3 34002 x0.1% + legacy 32104 SoC)
docker compose run --rm venuspilot python -m venuspilot.cli probe-battery
docker compose run --rm venuspilot python -m venuspilot.cli probe-battery --test-neutral --test-charge-order

# 3. Run a one-shot plan on live prices + solar forecast
docker compose run --rm venuspilot python -m venuspilot.cli plan-once --soc 50 --use-db --all
```

> **Why `plan-once` can differ from `/schedule`:** Without `--use-db`, `plan-once` uses cold-start default calibration without SQLite balance history. Additionally, `mode_hysteresis_eur` applies only to the active quarter (`t = 0`) using the live previous mode.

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
2. **Dashboards:** Open `http://<host-ip>:8080/live` (energy flow, 10m rolling chart & Calibration 2.0) and `http://<host-ip>:8080/schedule` (strategic LP schedule) in your browser — both display cleanly with the `SHADOW MODE` badge.
3. **1-second zero-export loop:** Turn on a kettle (~2 kW) and verify the battery (via physical CT or AstraMeter/`uni-meter`) compensates within ~1 second.
4. **Shadow Mode decisions:** Check `docker compose logs venuspilot` around `13:05–13:15` (when official tomorrow prices arrive) and verify `[SHADOW MODE]` logs show logical transitions with zero hardware errors.
5. **EV webhook (if you have an EV):** Test `POST /api/ev` with `{"charging": true}` (`EV_PAUSE` engages immediately) and `{"charging": false}` (releases after 45 s debounce).

### Switching to Live Mode

1. Confirm `WEBHOOK_SECRET` in `.env` is a strong random value (non-empty).
2. Set `DRY_RUN=false` in `.env` (and in `config/config.yaml` under `battery.driver.dry_run` if overridden there).
3. Recreate services:
   ```bash
   docker compose up -d
   ```

---

## 6. Smart-Home & EV Integration (Generic HTTP API)

Because VenusPilot's API is vendor-neutral, **any** smart-home system (Homey, Home Assistant, Node-RED, Domoticz, cron scripts) can integrate directly. Explore all endpoints interactively at `http://<host-ip>:8080/docs`.

### Triggering `EV_PAUSE` (`POST /api/ev`)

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

### Household Presence (`POST /api/state`, Optional)

When leaving for **a full day or vacation**, switch to `away` so the planner uses your learned `away_base_load_w` floor and excludes `away` quarters from normal load calibration. Skip this for short errands (1–2 hours). An optional `ttl_hours` guarantees automatic return to `home` even if a webhook is missed:

```bash
curl -X POST http://<host-ip>:8080/api/state \
  -H "Content-Type: application/json" \
  -H "X-API-Key: <YOUR_WEBHOOK_SECRET>" \
  -d '{"state": "away", "ttl_hours": 72}'
```

### Pushing Live Solar Generation (`POST /api/pv`, Optional)

Push live inverter wattage periodically (every **30–60 s**, even when unchanged) so VenusPilot can calibrate `pv_factor`, PV multi-plane weights, and daytime load blocks:

```bash
curl -X POST http://<host-ip>:8080/api/pv \
  -H "Content-Type: application/json" \
  -H "X-API-Key: <YOUR_WEBHOOK_SECRET>" \
  -d '{"power_w": 1450.0}'
```

### Manual Override (`POST /api/override`)

```bash
# Force HOLD, CHARGE, DISCHARGE, EXPORT, or return to AUTO (persisted across restarts):
curl -X POST http://<host-ip>:8080/api/override \
  -H "Content-Type: application/json" \
  -H "X-API-Key: <YOUR_WEBHOOK_SECRET>" \
  -d '{"mode": "CHARGE", "duration_minutes": 90, "charge_power_w": 1500, "target_soc_pct": 90}'
```

### Embedding Dashboards & Monitoring Alarms

- Embed `http://<host-ip>:8080/live` or `http://<host-ip>:8080/schedule` as a Web/iframe card in Homey Dashboard, Home Assistant, or any browser (keep port `8080` strictly on your local LAN or VPN such as Tailscale).
- Poll `GET /api/status` and `GET /api/live` from any smart-home hub (or a dedicated Homey SDK 3 app) for live telemetry, daily totals (`today`), `pv_charging`, `curtail_pv_recommended`, Calibration 2.0, and structured `alarms`.

<details>
<summary><strong>Proxmox / Debian 13 (Trixie) VM Tips (click to expand)</strong></summary>

- **NTP / `timedatectl`:** On minimal Debian 13 VMs, install `dbus` and `systemd-timesyncd` (`sudo apt install -y dbus systemd-timesyncd`) so container clocks stay accurate for 15-minute alignment.
- **`qemu-guest-agent`:** After `sudo apt install -y qemu-guest-agent`, perform a **cold poweroff** (`sudo poweroff`) and Start from Proxmox (a warm `reboot` does not activate virtio-serial or pending RAM changes).
- **Docker DNS after VM reboot:** If containers fail to resolve external hosts right after a VM reboot (DHCP race), pin fallback DNS in `/etc/docker/daemon.json` (e.g. `{"dns": ["192.168.1.1", "1.1.1.1"]}`) and restart Docker.

</details>

---

## 7. Daily Operations, Safe Upgrades & Troubleshooting

```bash
# Weekly performance, savings, calibration, and hardware write counts
docker compose run --rm venuspilot python -m venuspilot.cli report --days 7

# Offline regret analysis: compare your actual results vs. dumb 24/7 and an LP oracle
docker compose run --rm venuspilot python -m venuspilot.cli regret --days 14
docker compose run --rm venuspilot python -m venuspilot.cli regret --days 14 --deg 0.03

# Query bounded logs over HTTP (with automatic secret masking)
curl -H "X-API-Key: <YOUR_WEBHOOK_SECRET>" "http://<host-ip>:8080/api/logs?level=WARNING&limit=50"
```

- **Automated backups:** VenusPilot writes a clean daily SQLite backup at `03:20` local time into `/data/backups/` (7-day retention).
- **Updating safely (`scripts/deploy.sh`):** Always deploy a tagged release with the included helper, which builds `venuspilot` with `--pull`, recreates **all** active profile services (`venuspilot` + `p1-bridge`, so they stay on the exact same image version), verifies `/health`, and prunes dangling images:
  ```bash
  ./scripts/deploy.sh v0.1.0-rc.31                  # standard release deploy
  ./scripts/deploy.sh v0.1.0-rc.31 --pull-sidecars  # also refresh epexpredictor / astrameter / uni-meter
  ```

### Quick Troubleshooting

| Symptom | Likely Cause | Fix |
| :--- | :--- | :--- |
| `POST /api/ev` or `/api/override` returns `503` | `DRY_RUN=false` with empty `WEBHOOK_SECRET` | Set a non-empty `WEBHOOK_SECRET` in `.env` and run `docker compose up -d`. |
| `probe-battery` times out on Marstek | Wi-Fi instead of wired Ethernet, wrong IP, or another Modbus client connected | Use wired UTP, verify `MARSTEK_HOST`, and ensure only VenusPilot connects to `:502`. |
| `/health` returns `503` right after boot | Normal during the first few seconds while polling initializes | Wait up to 2 minutes; check `docker compose logs venuspilot` if it persists. |
| Battery stays in `HOLD` on sunny or afternoon hours | Price is below the discharge cutoff (saving charge for a pricier evening peak) | Hover/tap any bar on `/schedule` to see the exact shadow-price cutoff (`dis > € ...`). |
| `EpexPredictor` tail missing right after reboot | `epexpredictor` is still training LightGBM (~1–2 min after boot) | VenusPilot automatically retries on boot (4 × 25 s) and refreshes every 2 min until ready. |
| `p1-bridge` reports `stale` | Smart-meter dongle unreachable or Local API disabled | Check `P1_DONGLE_WS_URL` (`ws://<ip>/ws`) and `docker compose logs p1-bridge`. |
