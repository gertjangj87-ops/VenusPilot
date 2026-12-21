# Battery Adapters (`BatteryDriver`)

Every home-battery integration lives in its own subfolder under `src/venuspilot/adapters/batteries/<vendor_model>/`.

## Built-in Drivers

- **`marstek_venus_e3`** *(Core)* — Marstek Venus E 3.0 over local wired Modbus TCP (`:502`). See [marstek_venus_e3/README.md](marstek_venus_e3/README.md).
- **`simulator`** *(Core)* — In-memory virtual battery for local development and CI without physical hardware.

## Sign & Safety Contract

Every `BatteryDriver` (see [base.py](base.py)) MUST uphold these safety invariants:

1. **Power sign convention:** `ac_power_w > 0` = charging from AC; `ac_power_w < 0` = discharging to AC.
2. **Shadow Mode (`dry_run=True`):** `poll()` works normally, while `apply_mode()` performs **zero** hardware writes and returns `(True, False)`.
3. **Write-on-change:** Avoid writing identical settings on every 15-minute tick to protect inverter flash/EEPROM endurance.
4. **Shared core safety primitives:** Reuse `SocGlitchFilter` and `BalanceMonitor` from `venuspilot.core.safety` instead of reimplementing glitch filtering or 100% cell balancing.
5. **Declare `BatteryCapabilities` accurately:**
   - `supports_export=False`: VenusPilot automatically disables `EXPORT` in the LP planner.
   - `supports_target_soc_hardware`: whether the inverter enforces `cmd.target_soc_pct` autonomously on crash.
   - `absorbs_pv_in_hold`: whether the inverter still absorbs unexpected solar surplus while discharging is blocked (`HOLD`).
6. **Hardware limits:** Clamp charge/discharge power to `[0, max_charge_w]` / `[0, max_discharge_w]` using `battery_cfg.round_power_w()`.

## How to Add a New Battery

1. Create `src/venuspilot/adapters/batteries/<vendor_model>/` and copy [`_template.py`](_template.py) to `driver.py` (plus `__init__.py` and a short `README.md` documenting firmware/wiring requirements).
2. Implement `poll()`, `apply_mode()`, `check_outage()`, and `close()`.
3. Register your factory with `@register_battery("<vendor_model>", tier="community", description="...")` and add the package path to `_BUILTIN_MODULES` in [`../registry.py`](../registry.py).
4. Subclass `BatteryDriverContractTests` from `tests/contracts/battery_contract.py` in your unit test file.
5. Test in Shadow Mode (`DRY_RUN=true`) on real hardware before enabling live writes.
