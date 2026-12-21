# AstraMeter Profile (`COMPOSE_PROFILES=p1-bridge,astrameter`)

[AstraMeter](https://github.com/tomquist/astrameter) emulates a virtual Marstek CT002 or Shelly Pro 3EM over UDP so compatible batteries regulate net grid exchange to 0 W in roughly `0.6–1.0 s`.

## Setup

1. Copy the config template:
   ```bash
   cp config/astrameter/config.ini.example config/astrameter/config.ini
   ```
2. Set `COMPOSE_PROFILES=p1-bridge,astrameter` in `.env` (already the default).
3. Start the stack:
   ```bash
   docker compose up -d
   ```
4. Pair the virtual CT002 / Shelly meter in your battery app once.

## Notes
- `astrameter` runs with `network_mode: host` (required for UDP discovery) and reads `p1-bridge` via host loopback (`http://127.0.0.1:8081/api/p1`).
- Keep `DASHBOARD_ALLOW_WRITE = False` so the LAN web UI (`:52500`) stays read-only.
- Once verified, pin the image tag/digest in `docker-compose.yml`.
