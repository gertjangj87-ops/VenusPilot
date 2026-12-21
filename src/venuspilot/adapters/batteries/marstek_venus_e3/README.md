# Marstek Venus E 3.0 Battery Adapter (`marstek_venus_e3`)

- **Support Tier:** Core (Hardware-targeted reference driver)
- **Protocol:** Local wired Modbus TCP (`:502`, Unit ID `1`, firmware V144+)
- **Capabilities:** `CHARGE` (with hardware `42011 TARGET_SOC` crash safety), `DISCHARGE` (native self-consumption with virtual/physical CT), `HOLD` (`44003 = 0` keeping PV surplus absorption active, or `force_standby` fallback), `EXPORT` (Force Discharge `42010 = 2`, `42021 = W`), `EV_PAUSE`.

## Configuration (`config/config.yaml`)

```yaml
battery:
  type: "marstek_venus_e3"
  nominal_capacity_kwh: 5.12
  usable_capacity_kwh: 4.70
  min_soc_pct: 12.0
  max_soc_pct: 100.0
  max_charge_w: 800
  max_discharge_w: 800
  driver:
    host: "192.168.1.50"
    port: 502
    dry_run: true
    neutral_strategy: "max_discharge_zero"
```

## Hardware Verification

Run the built-in diagnostic probe before switching `DRY_RUN=false`:

```bash
docker compose run --rm venuspilot python -m venuspilot.cli probe-battery --test-neutral --test-charge-order
```
