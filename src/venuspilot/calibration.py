"""Backwards-compatible module alias for `venuspilot.core.calibration`."""

from __future__ import annotations

import sys

from venuspilot.core import calibration as _impl

sys.modules[__name__] = _impl
