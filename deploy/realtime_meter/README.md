# Real-Time Meter Sidecars (1-Second Zero-Export Layer)

VenusPilot separates **15-minute strategic planning** (the `venuspilot` container) from **sub-second zero-export balancing** (the fast loop that tracks passing clouds and appliances).

How you handle the 1-second loop depends on your battery hardware — select the matching Docker Compose profile via `COMPOSE_PROFILES` in `.env`:

| Profile (`COMPOSE_PROFILES`) | When to Use | Containers Started |
| :--- | :--- | :--- |
| **`p1-bridge,astrameter`** *(default)* | Batteries that read a virtual CT002 / Shelly Pro 3EM over UDP (e.g., Marstek Venus E 3.0) with a DSMR P1 dongle | `venuspilot` + `p1-bridge` + `astrameter` |
| **`p1-bridge,uni-meter`** | Alternative virtual smart-meter emulator (`uni-meter`, popular for Zendure, Marstek, Hoymiles, Shelly emulation) | `venuspilot` + `p1-bridge` + `uni-meter` |
| **`p1-bridge`** | You have a **physical CT clamp** (e.g., Marstek CT002/CT003 or Shelly Pro 3EM) for the 1s loop, and only want `p1-bridge` for VenusPilot's 30s meter polling | `venuspilot` + `p1-bridge` |
| *(empty)* | You use a physical CT clamp (or built-in P1 battery like Sessy) **and** a direct `MeterProvider` in `config.yaml` (no `p1-bridge` needed) | `venuspilot` only |

## Adding a New Real-Time Meter Alternative

1. Create a subfolder `deploy/realtime_meter/<name>/` with a `README.md` and `config.<ext>.example`.
2. Add an optional service in `docker-compose.yml` tagged with `profiles: ["<name>"]`.
3. Configure the sidecar to read net grid power from `http://127.0.0.1:8081/api/p1` (JSON path `$.power_w`, positive = import, negative = export) or directly from your meter hardware.
4. Keep write endpoints disabled on host-network web dashboards (e.g. `DASHBOARD_ALLOW_WRITE = False`).
