"""Backwards-compatible module alias for `venuspilot.core.models`."""

from __future__ import annotations

import sys

from venuspilot.core import models as _impl

sys.modules[__name__] = _impl
