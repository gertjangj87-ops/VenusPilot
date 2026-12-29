"""Vendor-neutral battery safety primitives shared across all BatteryDriver adapters.

Includes:
- `SocGlitchFilter`: filters transient BMS 0% glitches and physically impossible SoC jumps.
- `BalanceMonitor`: tracks periodic 7-14 day 100% LFP cell balancing and safe taper/timeout exit.
- `ModeCommand`: normalized strategic command dispatched to any `BatteryDriver`.
"""

from __future__ import annotations

import logging
import math
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Protocol

from venuspilot.core.models import BatteryMode

logger = logging.getLogger("venuspilot.safety")


class BalanceSettings(Protocol):
    """Minimal settings protocol required by `BalanceMonitor`."""

    balance_soft_days: int
    balance_hard_days: int
    balance_taper_w: int
    balance_taper_minutes: int
    balance_timeout_minutes: int


class SocGlitchFilter:
    """Filters transient BMS 0% glitches and physically impossible SoC jumps."""

    def __init__(
        self,
        max_jump_pct: float = 15.0,
        confirm_reads: int = 3,
        confirm_band_pct: float = 2.0,
    ) -> None:
        self.max_jump_pct = max_jump_pct
        self.confirm_reads = max(1, confirm_reads)
        self.confirm_band_pct = max(2.0, float(confirm_band_pct))
        self.last_valid_soc: float | None = None
        self._suspect_count: int = 0
        self._suspect_value: float | None = None
        self._glitches_suppressed: int = 0

    @property
    def is_settled(self) -> bool:
        """True once at least one confirmed non-glitch SoC reading has been accepted."""
        return self.last_valid_soc is not None

    def consume_glitches_suppressed(self) -> int:
        """Return and reset count of suppressed BMS SoC glitches since last consume."""
        count = self._glitches_suppressed
        self._glitches_suppressed = 0
        return count

    def filter(self, raw_soc: float) -> float:
        # Reject non-finite or out-of-range hardware values
        if not math.isfinite(raw_soc) or raw_soc < 0.0 or raw_soc > 100.0:
            self._glitches_suppressed += 1
            if self.last_valid_soc is not None:
                logger.warning("Ignoring invalid/out-of-range SoC=%s; holding %.1f%%", raw_soc, self.last_valid_soc)
                return self.last_valid_soc
            if not math.isfinite(raw_soc):
                return 0.0
            return max(0.0, min(100.0, raw_soc))

        if self.last_valid_soc is None:
            # Avoid locking onto an initial 0% glitch on startup until confirmed
            if raw_soc == 0.0 and self.confirm_reads > 1:
                self._suspect_count += 1
                if self._suspect_count < self.confirm_reads:
                    self._glitches_suppressed += 1
                    logger.warning(
                        "Startup SoC=0%% suspected BMS glitch (%d/%d); waiting",
                        self._suspect_count,
                        self.confirm_reads,
                    )
                    return 0.0
            self.last_valid_soc = raw_soc
            self._suspect_count = 0
            return raw_soc

        jump = abs(raw_soc - self.last_valid_soc)
        is_zero_glitch = raw_soc == 0.0 and self.last_valid_soc >= 5.0
        is_large_jump = jump > self.max_jump_pct

        if is_zero_glitch or is_large_jump:
            if self._suspect_value is not None and abs(raw_soc - self._suspect_value) <= self.confirm_band_pct:
                self._suspect_count += 1
                self._suspect_value = raw_soc
            else:
                self._suspect_value = raw_soc
                self._suspect_count = 1

            if self._suspect_count >= self.confirm_reads:
                logger.warning(
                    "Accepted large SoC shift %.1f%% -> %.1f%% after %d consecutive reads",
                    self.last_valid_soc,
                    raw_soc,
                    self._suspect_count,
                )
                self.last_valid_soc = raw_soc
                self._suspect_count = 0
                self._suspect_value = None
                return raw_soc

            self._glitches_suppressed += 1
            logger.warning(
                "Filtered BMS SoC glitch raw=%.1f%% (held=%.1f%%, confirm=%d/%d)",
                raw_soc,
                self.last_valid_soc,
                self._suspect_count,
                self.confirm_reads,
            )
            return self.last_valid_soc

        # Normal reading
        self.last_valid_soc = raw_soc
        self._suspect_count = 0
        self._suspect_value = None
        return raw_soc


class BalanceMonitor:
    """Tracks periodic 7-14 day LFP 100% cell balancing and safe taper/timeout exit."""

    def __init__(self, balance_cfg: BalanceSettings, *, max_soc_pct: float = 100.0) -> None:
        self.cfg = balance_cfg
        self.max_soc_pct = float(max_soc_pct)
        self._high_soc_elapsed_s: float = 0.0
        self._last_high_soc_obs_mono: float | None = None
        self._low_soc_reset_streak: int = 0
        self._taper_since_mono: float | None = None
        self._taper_high_power_streak: int = 0

    @property
    def high_soc_elapsed_s(self) -> float:
        return self._high_soc_elapsed_s

    def restore_high_soc_elapsed_s(self, seconds: float) -> None:
        """Restore persisted cumulative balance timeout progress after container restart."""
        self._high_soc_elapsed_s = max(0.0, float(seconds))
        self._last_high_soc_obs_mono = None
        self._low_soc_reset_streak = 0

    @staticmethod
    def _resolve_mono(now_mono: float | None) -> float:
        return now_mono if now_mono is not None else time.monotonic()

    def status(
        self,
        last_full_balance_at: datetime | None,
        *,
        now_utc: datetime | None = None,
    ) -> tuple[bool, bool]:
        """Return `(needs_soft_balance, needs_hard_balance)`."""
        ts_now = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
        if last_full_balance_at is None:
            return True, False
        age = ts_now - last_full_balance_at
        if age >= timedelta(days=self.cfg.balance_hard_days):
            return True, True
        if age >= timedelta(days=self.cfg.balance_soft_days):
            return True, False
        return False, False

    def observe(
        self,
        *,
        soc_pct: float,
        ac_power_w: int,
        is_actively_charging_context: bool = True,
        firmware_reset_done: bool = False,
        now_utc: datetime | None = None,  # noqa: ARG002 - kept for compatibility
        now_mono: float | None = None,
    ) -> bool:
        """Observe live telemetry during balancing. Returns `True` when 100% balance is complete."""
        low_reset_soc = self.max_soc_pct - 3.0
        high_timer_soc = self.max_soc_pct - 2.0
        taper_soc = self.max_soc_pct - 1.0
        poll_iv = float(getattr(self.cfg, "poll_interval_s", 30.0))
        max_poll_dt_s = max(120.0, 4.0 * poll_iv)

        if not is_actively_charging_context and not firmware_reset_done:
            self._last_high_soc_obs_mono = None
            if soc_pct < low_reset_soc:
                self._low_soc_reset_streak += 1
                if self._low_soc_reset_streak >= 3:
                    self._high_soc_elapsed_s = 0.0
                    self._low_soc_reset_streak = 0
            else:
                self._low_soc_reset_streak = 0
            self._taper_since_mono = None
            self._taper_high_power_streak = 0
            return False

        ts_mono = self._resolve_mono(now_mono)

        if soc_pct >= high_timer_soc:
            self._low_soc_reset_streak = 0
            if self._last_high_soc_obs_mono is not None:
                # Clamp per-poll delta so a network outage cannot artificially finish the balance timeout
                dt_s = min(max_poll_dt_s, max(0.0, ts_mono - self._last_high_soc_obs_mono))
                self._high_soc_elapsed_s += dt_s
            self._last_high_soc_obs_mono = ts_mono
            if self._high_soc_elapsed_s >= self.cfg.balance_timeout_minutes * 60.0:
                logger.info(
                    "100%% balancing completed via hard safety timeout (%d min cumulative at SoC>=%.0f%%)",
                    self.cfg.balance_timeout_minutes,
                    high_timer_soc,
                )
                self.reset()
                return True
        elif soc_pct >= low_reset_soc:
            self._last_high_soc_obs_mono = None
            self._low_soc_reset_streak = 0
        else:
            self._last_high_soc_obs_mono = None
            self._low_soc_reset_streak += 1
            if self._low_soc_reset_streak >= 3:
                self._high_soc_elapsed_s = 0.0
                self._low_soc_reset_streak = 0

        taper_soc_ok = soc_pct >= taper_soc or (firmware_reset_done and soc_pct >= high_timer_soc)
        if taper_soc_ok:
            if firmware_reset_done or abs(ac_power_w) <= self.cfg.balance_taper_w:
                self._taper_high_power_streak = 0
                if self._taper_since_mono is None:
                    self._taper_since_mono = ts_mono
                if (ts_mono - self._taper_since_mono) >= self.cfg.balance_taper_minutes * 60.0:
                    logger.info(
                        "100%% balancing completed via low taper current (|P|<=%dW for %d min at SoC=%.1f%%)",
                        self.cfg.balance_taper_w,
                        self.cfg.balance_taper_minutes,
                        soc_pct,
                    )
                    self.reset()
                    return True
            elif abs(ac_power_w) > (self.cfg.balance_taper_w + 20):
                self._taper_high_power_streak += 1
                if self._taper_high_power_streak >= 2:
                    self._taper_since_mono = None
        else:
            self._taper_since_mono = None
            self._taper_high_power_streak = 0

        return False

    def reset(self) -> None:
        self._high_soc_elapsed_s = 0.0
        self._last_high_soc_obs_mono = None
        self._low_soc_reset_streak = 0
        self._taper_since_mono = None
        self._taper_high_power_streak = 0


@dataclass(frozen=True)
class ModeCommand:
    """Normalized strategic command applied by any `BatteryDriver`."""

    mode: BatteryMode
    charge_power_w: int | None = None
    discharge_power_w: int | None = None
    target_soc_pct: int = 100
    block_pv_charge: bool = False
    reason: str = field(default="", compare=False)

    def __post_init__(self) -> None:
        if self.mode != BatteryMode.CHARGE:
            object.__setattr__(self, "charge_power_w", None)
        if self.mode != BatteryMode.EXPORT:
            object.__setattr__(self, "discharge_power_w", None)
        if self.mode != BatteryMode.HOLD:
            object.__setattr__(self, "block_pv_charge", False)
