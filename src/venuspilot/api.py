"""Backwards-compatible module alias for `venuspilot.core.api`."""

from __future__ import annotations

import sys

from venuspilot.core import api as _impl

sys.modules[__name__] = _impl
