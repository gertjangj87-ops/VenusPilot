"""Backwards-compatible module alias & CLI entrypoint for `venuspilot.core.cli`."""

from __future__ import annotations

import sys

from venuspilot.core import cli as _impl

if __name__ == "__main__":
    _impl.main()
else:
    sys.modules[__name__] = _impl
