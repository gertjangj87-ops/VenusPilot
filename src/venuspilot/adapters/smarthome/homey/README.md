# Homey Pro / Self-Hosted Smart-Home Adapter (`homey`)

- **Support Tier:** Core
- **Protocol:** Homey Local API (`Authorization: Bearer <HOMEY_API_KEY>`) + Logic Webhook (`GET /webhook?event=...&tag=...`)
- **Features:**
  - Pushes 7 status fields every 60 s (and on mode changes) to an Advanced Virtual Device (Device Capabilities app).
  - Sends deduplicated operational alerts with monotonic 30-minute cooldown.
  - Optional nightly 7-day Insights backfill, live PV inverter polling, and EV charger polling fallback.

## Verification

```bash
docker compose run --rm venuspilot python -m venuspilot.cli probe-smarthome
```
