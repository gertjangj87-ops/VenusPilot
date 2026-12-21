"""Backwards-compatible module alias for `venuspilot.core.config`."""

from __future__ import annotations

import sys

from venuspilot.core import config as _impl

sys.modules[__name__] = _impl
