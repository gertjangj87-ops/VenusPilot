# uni-meter Profile (`COMPOSE_PROFILES=p1-bridge,uni-meter`)

[uni-meter](https://github.com/sdeigm/uni-meter) is a popular community alternative to AstraMeter that emulates a Shelly Pro 3EM or EcoTracker over UDP for Marstek, Zendure, Hoymiles, and other home batteries.

## Setup

1. Copy the starter config:
   ```bash
   mkdir -p config/uni-meter
   cp deploy/realtime_meter/uni-meter/config.conf.example config/uni-meter/uni-meter.conf
   ```
2. Verify the input keys against your installed `uni-meter` version (`ghcr.io/sdeigm/uni-meter`).
3. Set `COMPOSE_PROFILES=p1-bridge,uni-meter` in `.env`.
4. Start the stack:
   ```bash
   docker compose up -d
   ```

> **Tier:** Community / Experimental — verify UDP discovery and stale-meter fail-safe behavior in Shadow Mode (`DRY_RUN=true`) before going live.
