"""Backwards-compatible module alias for `venuspilot.core.storage`."""

from __future__ import annotations

import sys

from venuspilot.core import storage as _impl

sys.modules[__name__] = _impl
