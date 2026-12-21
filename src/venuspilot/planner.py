"""Backwards-compatible module alias for `venuspilot.core.planner`."""

from __future__ import annotations

import sys

from venuspilot.core import planner as _impl

sys.modules[__name__] = _impl
