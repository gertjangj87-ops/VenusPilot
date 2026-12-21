"""Backwards-compatible module alias for `venuspilot.core.regret`."""

from __future__ import annotations

import sys

from venuspilot.core import regret as _impl

sys.modules[__name__] = _impl
