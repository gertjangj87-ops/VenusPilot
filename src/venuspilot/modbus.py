"""Backwards-compatible module alias for `venuspilot.adapters.batteries.marstek_venus_e3.driver`."""

from __future__ import annotations

import sys

from venuspilot.adapters.batteries.marstek_venus_e3 import driver as _impl

sys.modules[__name__] = _impl
