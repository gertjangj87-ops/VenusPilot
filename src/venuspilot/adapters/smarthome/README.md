# Smart-Home & Notification Adapters (`SmartHomeAdapter`)

Smart-home integrations live under `src/venuspilot/adapters/smarthome/<platform>/`.

## Built-in Adapters

- **`homey`** *(Core)* — Homey Pro / Self-Hosted Local API (7 AVD status fields, Logic Webhook alerts, optional 7-day Insights backfill, live PV polling, and EV charger polling fallback). See [homey/README.md](homey/README.md).
- **`none`** *(Core)* — Headless standalone mode (no smart-home hub needed; uses VenusPilot's built-in `/schedule` dashboard and HTTP API directly).

> **Note:** Incoming webhooks (`POST /api/ev` and `POST /api/override`) live on VenusPilot's vendor-neutral HTTP API (`:8080`), so **any** smart-home system (Home Assistant, Node-RED, Domoticz, shell scripts) can trigger `EV_PAUSE` or manual overrides even when running `smarthome.type: "none"`.

## Contract Rules ([base.py](base.py))

1. **Never crash the engine on hub downtime:** `push_status()`, `send_alert()`, `poll_live_pv_w()`, and `poll_ev_charging()` should log warnings and return `False` / `None` rather than raising unhandled exceptions during hub reboots.
2. **Monotonic alert cooldown:** Deduplicate repeated operational alerts using `time.monotonic()` so outages do not spam push notifications.
3. **Optional hooks:** Returning `([], [])` from `fetch_history_7d()` or `None` from `poll_live_pv_w()` / `poll_ev_charging()` is always valid.

## How to Add a New Smart-Home Adapter (e.g. Home Assistant, MQTT, Telegram/ntfy)

1. Copy [`_template.py`](_template.py) to `src/venuspilot/adapters/smarthome/<name>/adapter.py` (plus `__init__.py` and `README.md`).
2. Register with `@register_smarthome("<name>", tier="community", description="...")` and add the module to `_BUILTIN_MODULES` in [`../registry.py`](../registry.py).
3. Subclass `SmartHomeAdapterContractTests` from `tests/contracts/smarthome_contract.py` and verify with `pytest -v`.
