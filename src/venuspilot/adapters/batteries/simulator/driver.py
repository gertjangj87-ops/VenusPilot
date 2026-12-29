"""Realistic in-memory digital-twin battery adapter for dry-run, development & testing."""

from __future__ import annotations

from datetime import datetime, timezone
import logging
import math
import time

from venuspilot.adapters.batteries.base import BatteryCapabilities, empty_modbus_stats
from venuspilot.adapters.registry import register_battery
from venuspilot.core.config import BatteryConfig, ModbusConfig, NeutralStrategy, Settings
from venuspilot.core.models import BatteryMode, BatteryTelemetry
from venuspilot.core.safety import BalanceMonitor, ModeCommand, SocGlitchFilter

logger = logging.getLogger("venuspilot.adapters.batteries.simulator")


def _lfp_pack_voltage_v(soc_pct: float, ac_power_w: int) -> float:
    """Realistic 16S LiFePO4 pack voltage curve (V) with mild IR sag/rise under load."""
    s = max(0.0, min(100.0, float(soc_pct)))
    if s <= 12.0:
        ocv = 50.0 + (s / 12.0) * 1.8
    elif s <= 90.0:
        ocv = 51.8 + ((s - 12.0) / 78.0) * 2.2
    elif s <= 98.0:
        ocv = 54.0 + ((s - 90.0) / 8.0) * 0.8
    else:
        ocv = 54.8 + ((s - 98.0) / 2.0) * 1.2
    # Slight internal resistance shift (+0.4 V at +800 W charge, -0.4 V at -800 W discharge)
    return round(ocv + 0.0005 * float(ac_power_w), 2)


class SimulatedBatteryDriver:
    """Realistic virtual home battery obeying the full `BatteryDriver` contract.

    Simulates a full Marstek-like AC-coupled LFP battery in real time:
      - Works in both Shadow Mode (`DRY_RUN=true`) and Live Mode (`DRY_RUN=false`)
        while strictly performing zero hardware writes when `dry_run=True`.
      - `CHARGE`: force-charges up to `target_soc_pct` (with LFP CV taper near 98–100%),
        then stops automatically (`charge_stopped_by_bms=True`, `force_mode_reg=0`).
      - `EXPORT`: force-discharges down to `target_soc_pct` / `min_soc_pct`.
      - `DISCHARGE`: zero-export self-consumption against real P1 grid power
        (discharges to cover house import up to `max_discharge_w`, absorbs PV export
        up to `max_charge_w`).
      - `HOLD` / `EV_PAUSE`: blocks discharging (`max_discharge=0 W`), still absorbs
        PV export up to `max_charge_w`.
      - Integrates energy with configurable `rte`, realistic standby `idle_loss_w`,
        exact AC-dischargeable capacity bounds, LFP pack voltage, and cumulative
        charge/discharge kWh counters.
      - Supports SQLite state persistence (`export_state` / `restore_state`) across restarts.
    """

    def __init__(
        self,
        battery_cfg: BatteryConfig,
        *,
        initial_soc_pct: float = 50.0,
        dry_run: bool = False,
        balance_cfg: ModbusConfig | None = None,
        rte: float = 0.80,
        idle_loss_w: float = 10.0,
        taper_start_soc_pct: float = 98.0,
        fallback_load_w: float = 400.0,
        ac_voltage_v: float = 230.0,
    ) -> None:
        self.battery_cfg = battery_cfg
        self.cfg = (
            balance_cfg.model_copy(update={"dry_run": dry_run})
            if balance_cfg is not None
            else ModbusConfig(dry_run=dry_run)
        )
        self.capabilities = BatteryCapabilities(
            supports_export=True,
            supports_target_soc_hardware=True,
            absorbs_pv_in_hold=(self.cfg.neutral_strategy == NeutralStrategy.MAX_DISCHARGE_ZERO),
            min_power_step_w=battery_cfg.power_step_w,
            is_simulated=True,
        )
        self.soc_filter = SocGlitchFilter(
            max_jump_pct=self.cfg.soc_glitch_max_jump_pct,
            confirm_reads=self.cfg.soc_glitch_confirm_reads,
            confirm_band_pct=max(2.0, min(5.0, 2.0 * float(self.cfg.poll_interval_s) / 30.0)),
        )
        self.balance_monitor = BalanceMonitor(self.cfg, max_soc_pct=battery_cfg.max_soc_pct)
        self._rte = max(0.50, min(1.0, float(rte)))
        self._idle_loss_w = max(0.0, float(idle_loss_w))
        self._taper_start_soc_pct = max(80.0, min(99.5, float(taper_start_soc_pct)))
        self._fallback_load_w = max(0.0, float(fallback_load_w))
        self._ac_voltage_v = max(100.0, min(480.0, float(ac_voltage_v)))

        self._soc_pct = max(battery_cfg.min_soc_pct, min(battery_cfg.max_soc_pct, float(initial_soc_pct)))
        self._ac_power_w = 0
        self._charge_stopped_by_bms = False
        self._force_mode_reg = 0
        self._total_charge_kwh = 0.0
        self._total_discharge_kwh = 0.0
        self._last_applied: ModeCommand | None = None
        self._grid_w: float | None = None
        self._writes_count = 0
        self._stats = empty_modbus_stats()
        self._last_poll_mono: float | None = None
        self.poll_attempts = 0
        self.poll_successes = 0

    @property
    def is_configured(self) -> bool:
        return True

    @property
    def drift_circuit_open(self) -> bool:
        return False

    @property
    def uptime_pct(self) -> float:
        return 100.0 if self.poll_attempts == 0 else round(100.0 * self.poll_successes / self.poll_attempts, 1)

    def update_grid_context(self, grid_w: float | None) -> None:
        """Supply the latest real smart-meter power (`> 0` import, `< 0` PV export) for self-consumption."""
        if grid_w is None or not math.isfinite(float(grid_w)):
            self._grid_w = None
        else:
            self._grid_w = float(grid_w)

    def export_state(self) -> dict[str, float]:
        """Return persistable simulator state for SQLite storage across restarts."""
        return {
            "soc_pct": round(self._soc_pct, 3),
            "total_charge_kwh": round(self._total_charge_kwh, 4),
            "total_discharge_kwh": round(self._total_discharge_kwh, 4),
        }

    def restore_state(self, state: dict[str, float]) -> None:
        """Restore persisted SoC and cumulative kWh counters from SQLite."""
        soc = state.get("soc_pct")
        if soc is not None and math.isfinite(float(soc)):
            self._soc_pct = max(
                self.battery_cfg.min_soc_pct,
                min(self.battery_cfg.max_soc_pct, float(soc)),
            )
        chg = state.get("total_charge_kwh")
        if chg is not None and math.isfinite(float(chg)) and float(chg) >= 0.0:
            self._total_charge_kwh = float(chg)
        dis = state.get("total_discharge_kwh")
        if dis is not None and math.isfinite(float(dis)) and float(dis) >= 0.0:
            self._total_discharge_kwh = float(dis)

    def consume_drift(self) -> bool:
        return False

    def consume_drift_circuit_alert(self) -> bool:
        return False

    def consume_write_register_calls(self) -> int:
        count = self._writes_count
        self._writes_count = 0
        return count

    def consume_modbus_stats(self) -> dict[str, int]:
        snap = dict(self._stats)
        self._stats = empty_modbus_stats()
        return snap

    def reset_drift_circuit_breaker(self) -> None:
        return None

    def check_outage(self, *, now_mono: float | None = None) -> tuple[bool, bool]:  # noqa: ARG002
        return False, False

    def reset_daily_uptime(self) -> None:
        self.poll_attempts = 0
        self.poll_successes = 0

    def _apply_cv_taper(self, requested_w: float, target_soc_pct: float) -> float:
        """Simulate realistic LFP constant-voltage charge tapering near 98–100% SoC."""
        if requested_w <= 0.0:
            return 0.0
        if target_soc_pct < 99.0 or self._soc_pct < self._taper_start_soc_pct:
            return requested_w
        span = max(0.2, self.battery_cfg.max_soc_pct - self._taper_start_soc_pct)
        frac_left = max(0.0, min(1.0, (self.battery_cfg.max_soc_pct - self._soc_pct) / span))
        min_taper_w = min(requested_w, 40.0)
        return min_taper_w + (requested_w - min_taper_w) * frac_left

    def _compute_instantaneous_power(self) -> tuple[int, int, bool]:
        """Determine `(ac_power_w, force_mode_reg, charge_stopped_by_bms)` for the active mode."""
        cmd = self._last_applied
        mode = cmd.mode if cmd is not None else BatteryMode.HOLD
        cfg = self.battery_cfg

        if mode == BatteryMode.CHARGE:
            target_soc = min(cfg.max_soc_pct, float(cmd.target_soc_pct if cmd else cfg.max_soc_pct))
            if self._soc_pct >= target_soc - 0.05:
                return 0, 0, True
            raw_w = cfg.max_charge_w if (cmd is None or cmd.charge_power_w is None) else cmd.charge_power_w
            req_w = float(cfg.round_power_w(raw_w, cfg.max_charge_w))
            eff_w = self._apply_cv_taper(req_w, target_soc)
            return max(0, int(round(eff_w))), 1, False

        if mode == BatteryMode.EXPORT:
            target_soc = max(cfg.min_soc_pct, float(cmd.target_soc_pct if cmd else cfg.min_soc_pct))
            if self._soc_pct <= target_soc + 0.05:
                return 0, 0, False
            raw_w = cfg.max_discharge_w if (cmd is None or cmd.discharge_power_w is None) else cmd.discharge_power_w
            req_w = cfg.round_power_w(raw_w, cfg.max_discharge_w)
            return -max(0, req_w), 2, False

        if mode == BatteryMode.DISCHARGE:
            eff_grid_w = self._grid_w if self._grid_w is not None else self._fallback_load_w
            if eff_grid_w > 0.0 and self._soc_pct > cfg.min_soc_pct + 0.01:
                dis_w = min(eff_grid_w, float(cfg.max_discharge_w))
                return -max(0, int(round(dis_w))), 0, False
            if eff_grid_w < 0.0 and self._soc_pct < cfg.max_soc_pct - 0.01:
                chg_w = min(-eff_grid_w, float(cfg.max_charge_w))
                eff_w = self._apply_cv_taper(chg_w, cfg.max_soc_pct)
                return max(0, int(round(eff_w))), 0, False
            return 0, 0, False

        # HOLD or EV_PAUSE: block discharging; absorb PV export surplus UNLESS `block_pv_charge=True`
        if cmd is not None and cmd.mode == BatteryMode.HOLD and cmd.block_pv_charge:
            return 0, 0, False
        if self._grid_w is not None and self._grid_w < 0.0 and self._soc_pct < cfg.max_soc_pct - 0.01:
            chg_w = min(-self._grid_w, float(cfg.max_charge_w))
            eff_w = self._apply_cv_taper(chg_w, cfg.max_soc_pct)
            return max(0, int(round(eff_w))), 0, False
        return 0, 0, False

    async def poll(
        self,
        *,
        now_utc: datetime | None = None,
        now_mono: float | None = None,
    ) -> BatteryTelemetry:
        self.poll_attempts += 1
        ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        ts_mono = now_mono if now_mono is not None else time.monotonic()

        dt_h = 0.0
        if self._last_poll_mono is not None and ts_mono > self._last_poll_mono:
            dt_h = min(0.25, (ts_mono - self._last_poll_mono) / 3600.0)
        self._last_poll_mono = ts_mono

        # Compute instantaneous power before integrating this interval
        desired_w, force_reg, stopped_bms = self._compute_instantaneous_power()
        actual_w = desired_w

        if dt_h > 0.0:
            cfg = self.battery_cfg
            e_cur = cfg.soc_to_usable_kwh(self._soc_pct)
            e_new = e_cur

            if desired_w > 0:
                cmd = self._last_applied
                if cmd is not None and cmd.mode == BatteryMode.CHARGE:
                    target_e = cfg.soc_to_usable_kwh(min(cfg.max_soc_pct, float(cmd.target_soc_pct)))
                else:
                    target_e = cfg.usable_capacity_kwh
                headroom_usable = max(0.0, target_e - e_cur)
                # 2-tier piecewise-linear charge efficiency matching planner LP
                low_w = float(min(cfg.charge_low_tier_w, cfg.max_charge_w))
                w_low = min(float(desired_w), low_w)
                w_high = max(0.0, float(desired_w) - w_low)
                eta_high = max(0.50, self._rte - cfg.charge_high_tier_rte_penalty)
                eff_rte = (
                    (w_low * self._rte + w_high * eta_high) / float(desired_w)
                    if desired_w > 0
                    else self._rte
                )
                requested_usable = (desired_w / 1000.0) * dt_h * eff_rte
                stored_usable = min(headroom_usable, requested_usable)
                actual_in_kwh = stored_usable / eff_rte if eff_rte > 0 else 0.0
                self._total_charge_kwh += actual_in_kwh
                e_new = e_cur + stored_usable
                actual_w = int(round((actual_in_kwh / dt_h) * 1000.0))
                if cmd is not None and cmd.mode == BatteryMode.CHARGE and (target_e - e_new) <= 1e-4:
                    stopped_bms = True
                    force_reg = 0
            elif desired_w < 0:
                cmd = self._last_applied
                if cmd is not None and cmd.mode == BatteryMode.EXPORT:
                    floor_e = cfg.soc_to_usable_kwh(max(cfg.min_soc_pct, float(cmd.target_soc_pct)))
                else:
                    floor_e = 0.0
                avail_usable = max(0.0, e_cur - floor_e)
                # 2-tier piecewise-linear discharge penalty matching planner LP
                abs_dis_w = float(-desired_w)
                low_dis_w = float(min(cfg.discharge_low_tier_w, cfg.max_discharge_w))
                w_dis_low = min(abs_dis_w, low_dis_w)
                w_dis_high = max(0.0, abs_dis_w - w_dis_low)
                dis_high_factor = 1.0 / max(0.50, 1.0 - cfg.discharge_high_tier_rte_penalty)
                eff_dis_factor = (
                    (w_dis_low + w_dis_high * dis_high_factor) / abs_dis_w
                    if abs_dis_w > 0
                    else 1.0
                )
                requested_out = (abs_dis_w / 1000.0) * dt_h
                max_ac_out = avail_usable / eff_dis_factor if eff_dis_factor > 0 else 0.0
                actual_out_kwh = min(max_ac_out, requested_out)
                self._total_discharge_kwh += actual_out_kwh
                e_new = max(floor_e, e_cur - actual_out_kwh * eff_dis_factor)
                actual_w = -int(round((actual_out_kwh / dt_h) * 1000.0))
                if cmd is not None and cmd.mode == BatteryMode.EXPORT and (e_new - floor_e) <= 1e-4:
                    force_reg = 0

            # Standby/BMS self-consumption loss (only above min_soc_pct so SoC stays >= min_soc_pct)
            if self._idle_loss_w > 0.0 and e_new > 0.0:
                idle_kwh = (self._idle_loss_w / 1000.0) * dt_h
                e_new = max(0.0, e_new - idle_kwh)

            self._soc_pct = cfg.usable_kwh_to_soc(e_new)

        self._ac_power_w = actual_w
        self._force_mode_reg = force_reg
        self._charge_stopped_by_bms = stopped_bms

        raw_soc = round(self._soc_pct, 1)
        filtered_soc = self.soc_filter.filter(raw_soc)
        pack_v = _lfp_pack_voltage_v(self._soc_pct, self._ac_power_w)
        # Align with Marstek Venus E 3.0 register 35100: 0=sleep, 1=standby, 2=charge, 3=discharge
        inv_state = 2 if self._ac_power_w > 0 else (3 if self._ac_power_w < 0 else 1)

        self.poll_successes += 1
        return BatteryTelemetry(
            timestamp=ts_now,
            battery_voltage_v=pack_v,
            battery_current_a=round(self._ac_power_w / pack_v, 2) if pack_v > 0 else 0.0,
            battery_power_dc_w=self._ac_power_w,
            soc_raw_pct=raw_soc,
            soc_filtered_pct=filtered_soc,
            ac_voltage_v=self._ac_voltage_v,
            ac_power_w=self._ac_power_w,
            total_charge_kwh=round(self._total_charge_kwh, 3),
            total_discharge_kwh=round(self._total_discharge_kwh, 3),
            inverter_state=inv_state,
            charge_stopped_by_bms=self._charge_stopped_by_bms,
            force_mode_reg=self._force_mode_reg,
            target_soc_reg=(
                self._last_applied.target_soc_pct
                if self._last_applied
                else int(round(self.battery_cfg.max_soc_pct))
            ),
            force_charge_power_reg=self._ac_power_w if self._force_mode_reg == 1 else 0,
            force_discharge_power_reg=-self._ac_power_w if self._force_mode_reg == 2 else 0,
            max_charge_reg=self.battery_cfg.max_charge_w,
            max_discharge_reg=(
                0
                if (self._last_applied and self._last_applied.mode in {BatteryMode.HOLD, BatteryMode.EV_PAUSE})
                else self.battery_cfg.max_discharge_w
            ),
        )

    async def apply_mode(
        self,
        cmd: ModeCommand,
        *,
        force: bool = False,
        now_mono: float | None = None,  # noqa: ARG002
    ) -> tuple[bool, bool]:
        if not force and self._last_applied == cmd:
            return True, False

        self._last_applied = cmd
        # Recompute instantaneous power immediately so UI/status reflects the mode change right away
        self._ac_power_w, self._force_mode_reg, self._charge_stopped_by_bms = (
            self._compute_instantaneous_power()
        )

        if self.cfg.dry_run:
            self._stats["shadow_writes"] += 1
            logger.info(
                "[SHADOW MODE] SimulatedBattery switched to %s (%s; SoC=%.1f%%, AC=%+d W)",
                cmd.mode.value,
                cmd.reason,
                self._soc_pct,
                self._ac_power_w,
            )
            return True, False

        self._writes_count += 1
        self._stats["writes"] += 1
        self._stats["ram_writes"] += 1
        return True, True

    async def close(self) -> None:
        return None


@register_battery(
    "simulator",
    description="Realistic in-memory virtual battery for dry-run, development and testing without hardware",
    tier="core",
)
def _build_simulator_battery(settings: Settings) -> SimulatedBatteryDriver:
    drv = settings.battery.driver
    return SimulatedBatteryDriver(
        settings.battery,
        initial_soc_pct=float(drv.get("initial_soc_pct", 50.0)),
        dry_run=bool(drv.get("dry_run", settings.modbus.dry_run)),
        balance_cfg=settings.modbus,
        rte=float(drv.get("rte", settings.calibration.rte_default)),
        idle_loss_w=float(drv.get("idle_loss_w", 10.0)),
        taper_start_soc_pct=float(drv.get("taper_start_soc_pct", max(80.0, settings.battery.max_soc_pct - 2.0))),
        fallback_load_w=float(drv.get("fallback_load_w", settings.calibration.night_block.default_w)),
        ac_voltage_v=float(drv.get("ac_voltage_v", 230.0)),
    )
