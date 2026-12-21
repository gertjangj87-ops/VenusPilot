"""Backwards-compatible module alias for `venuspilot.core.scheduler`."""

from __future__ import annotations

import sys

from venuspilot.core import scheduler as _impl

sys.modules[__name__] = _impl
