"""Backwards-compatible module alias for `venuspilot.adapters.smarthome.homey.adapter`."""

from __future__ import annotations

import sys

from venuspilot.adapters.smarthome.homey import adapter as _impl

sys.modules[__name__] = _impl
