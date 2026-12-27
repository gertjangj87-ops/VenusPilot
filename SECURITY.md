# Security & Hardware Safety Policy

## Electrical & Hardware Safety Disclaimer

VenusPilot controls physical energy storage systems connected to residential mains electricity.

- Always enforce **hardware power limits** in your battery's official app/settings (for example, `800 W` on a shared domestic circuit) independently of VenusPilot.
- Always start any new installation, firmware upgrade, or community adapter in **Shadow Mode (`DRY_RUN=true`)** first.
- On a single-phase home connection or shared circuit without dynamic EV load-balancing, set `planner.ev_block_grid_charging: true` to avoid overloading your main breaker.
- VenusPilot is provided under the MIT License without warranty; you remain responsible for compliance with local electrical codes and grid regulations.

## Network & API Security Guidelines

- Keep VenusPilot on your **local LAN / VPN (e.g., Tailscale)**; never expose port `8080` or `8081` directly to the public internet.
- Set a strong random `WEBHOOK_SECRET` in `.env` — authenticated endpoints (`POST /api/ev`, `POST /api/pv`, `POST /api/state`, `POST /api/override`, `GET /api/logs`) fail closed (`HTTP 503`) in live mode (`DRY_RUN=false`) if no secret is configured.
- Never commit `.env`, `config/config.yaml`, API keys, or SQLite databases.

## Reporting a Vulnerability

If you discover a security vulnerability (authentication bypass, secret leakage, unsafe hardware command path, etc.):

1. **Do not** open a public GitHub issue with exploit details.
2. Use GitHub's **Private Vulnerability Reporting** ("Security" tab → "Report a vulnerability") or contact the repository maintainers privately.
3. Include steps to reproduce, affected version/tag, and potential impact. We aim to acknowledge reports within 72 hours and publish a fix promptly.
