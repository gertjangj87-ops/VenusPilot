## Summary

Describe what this PR changes and why.

## Type of Change

- [ ] Bug fix
- [ ] New adapter (battery / price / solar / meter / smart-home / realtime meter)
- [ ] Core improvement
- [ ] Documentation / simulations

## Verification Checklist

- [ ] `python -m compileall -q src tests scripts` passes
- [ ] `ruff check src tests scripts` passes
- [ ] `pytest -v` passes (including matching contract tests in `tests/contracts/` for any new adapter)
- [ ] No secrets, `.env` values, or personal IPs included
- [ ] Documentation updated (`README.md`, adapter `README.md`, and `docs/compatibility.md` if applicable)

### Hardware / Battery Adapter PRs Only

- [ ] `dry_run=True` (Shadow Mode) sends **zero** control writes
- [ ] Power limits clamped and rounded safely via `battery_cfg.round_power_w()`
- [ ] Write-on-change implemented (avoids unnecessary flash/EEPROM wear)
- [ ] Tested on real hardware in Shadow Mode (list model + firmware version below)

**Hardware / Firmware tested (if applicable):**
