"""Backwards-compatible module alias for `venuspilot.core.logging_utils`."""

from __future__ import annotations

import sys

from venuspilot.core import logging_utils as _impl

sys.modules[__name__] = _impl
