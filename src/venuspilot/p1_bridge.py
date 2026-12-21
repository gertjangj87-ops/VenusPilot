"""Backwards-compatible facade & entrypoint for the standalone DSMR P1-Bridge."""

from __future__ import annotations

import sys

from venuspilot.adapters.meters.dsmr_bridge import server as _impl

if __name__ == "__main__":
    _impl.run()
else:
    sys.modules[__name__] = _impl
