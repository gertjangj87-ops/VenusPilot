# Standalone DSMR P1-Bridge (`dsmr_bridge`)

The standalone `p1-bridge` container isolates the 1-second smart-meter stream from `venuspilot` restarts so virtual meters (AstraMeter / `uni-meter`) stay uninterrupted during upgrades.

- **Shared parser ([dsmr_parser.py](dsmr_parser.py)):** strict ASCII + CRC16-IBM verification (`allow_empty_crc=False`), net total power `1-0:1.7.0 - 1-0:2.7.0`, plausibility cap (`30 kW`), and cumulative kWh counters.
- **Shared HTTP server ([server.py](server.py)):** serves `GET /api/p1` (fails closed with HTTP `503` when stale, or `0 W` in `stale_http_mode=zero`) and `GET /health`.
- **Pluggable input sources ([sources/](sources/)):** built-in `homey_dongle_ws`; add new DSMR transports (USB serial, ESPHome TCP, etc.) by copying [`sources/_template.py`](sources/_template.py).
