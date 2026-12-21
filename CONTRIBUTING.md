# Contributing to VenusPilot

Thank you for helping grow **VenusPilot** into a reliable, open-source local home-battery controller!

VenusPilot is intentionally built around a **KISS Core + Adapters** design:
- Keep `src/venuspilot/core/` small, deterministic, vendor-neutral, and easy to audit.
- Put every hardware, price-feed, weather, smart-meter, and smart-home integration inside its own folder under [`src/venuspilot/adapters/`](src/venuspilot/adapters/README.md).

---

## Adding a New Adapter

You do **not** need to edit core planner, calibration, or scheduler code to support new hardware or services.

1. **Pick the right adapter folder** and read its `README.md`:
   - Battery inverter → [`src/venuspilot/adapters/batteries/`](src/venuspilot/adapters/batteries/README.md)
   - Electricity prices / tariffs → [`src/venuspilot/adapters/prices/`](src/venuspilot/adapters/prices/README.md)
   - Solar forecast → [`src/venuspilot/adapters/solar/`](src/venuspilot/adapters/solar/README.md)
   - Smart meter / P1 source → [`src/venuspilot/adapters/meters/`](src/venuspilot/adapters/meters/README.md)
   - Smart-home hub / notifications → [`src/venuspilot/adapters/smarthome/`](src/venuspilot/adapters/smarthome/README.md)
   - 1-second virtual meter sidecar → [`deploy/realtime_meter/`](deploy/realtime_meter/README.md)
2. **Copy `_template.py`** into a new subfolder (e.g., `adapters/batteries/<vendor_model>/driver.py`), plus `__init__.py` and a short `README.md`.
3. **Register your adapter** using the category decorator (`@register_battery`, `@register_price`, etc.) and add its module path to `_BUILTIN_MODULES` in `src/venuspilot/adapters/registry.py`.
4. **Add Contract Tests:** subclass the matching suite in `tests/contracts/` (`BatteryDriverContractTests`, `PriceProviderContractTests`, etc.) so all safety invariants are verified automatically in CI.
5. **Update the Compatibility Matrix:** add your adapter under the appropriate tier (`Community` or `Experimental`) in [`docs/compatibility.md`](docs/compatibility.md) and optionally list yourself in `.github/CODEOWNERS` for your adapter folder.

---

## Dependency & Code Quality Rules

- **Minimal core dependencies:** Avoid adding heavy dependencies to core `pyproject.toml`. Use stdlib + `httpx` wherever possible; if an adapter genuinely requires an extra library (e.g., MQTT or USB serial), keep imports lazy and discuss optional extras in an issue first.
- **English codebase & primary docs:** Code, comments, logs, API fields, tests, and primary documentation (`README.md`, `docs/*.md`) are written in English.
- **Verify locally before opening a Pull Request:**
  ```bash
  PYTHONPATH=src .venv/bin/python -m compileall -q src tests scripts
  .venv/bin/ruff check src tests scripts
  PYTHONPATH=src .venv/bin/pytest -v
  ```
- **Branching:** Branch off `develop` (`feat/<name>` or `fix/<name>`) and open your PR against `develop`. See [`docs/git_workflow.md`](docs/git_workflow.md) for details.

---

## Hardware Safety Requirements (Battery PRs)

Home batteries connect to mains power and wear on flash/EEPROM and LFP cells. Every battery driver PR must:
- Respect `dry_run=True` (Shadow Mode) with **zero** control writes.
- Enforce `max_charge_w`, `max_discharge_w`, and `power_step_w` via `battery_cfg.round_power_w()`.
- Implement write-on-change (avoid repeated identical writes every 15 minutes).
- Reuse `SocGlitchFilter` and `BalanceMonitor` from `venuspilot.core.safety`.
- Declare `BatteryCapabilities` honestly (`supports_export`, `supports_target_soc_hardware`, `absorbs_pv_in_hold`).
- Be verified in Shadow Mode (`DRY_RUN=true`) before requesting merge.
