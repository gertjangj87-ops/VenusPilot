# Physical CT Clamp / Built-in Meter (No Virtual Meter Sidecar)

If your home battery already reads a **physical CT clamp or smart meter directly** — for example:
- a wired Marstek CT002/CT003 or Shelly Pro 3EM in your breaker box,
- a Sessy battery connected directly to your smart meter P1 port, or
- a Victron MultiPlus + EM24/VM-3P75CT meter —

you do **not** need AstraMeter or `uni-meter`.

## Setup

- If VenusPilot still reads grid telemetry via `p1-bridge`:
  ```env
  COMPOSE_PROFILES=p1-bridge
  ```
- If VenusPilot reads grid telemetry directly via another `MeterProvider` (no `p1-bridge` needed):
  ```env
  COMPOSE_PROFILES=
  ```

Then start with `docker compose up -d`. Only the required containers will start.
