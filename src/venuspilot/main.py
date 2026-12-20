"""Main entrypoint for the VenusPilot strategic controller container."""

from __future__ import annotations

import logging

import uvicorn

from venuspilot.api import create_app
from venuspilot.config import load_settings
from venuspilot.scheduler import VenusPilotEngine


def run() -> None:
    settings = load_settings()
    logging.basicConfig(
        level=getattr(logging, settings.log_level, logging.INFO),
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )
    engine = VenusPilotEngine(settings)
    app = create_app(engine, manage_lifecycle=True)
    uvicorn.run(
        app,
        host=settings.api.host,
        port=settings.api.port,
        log_level=settings.log_level.lower(),
        access_log=False,
    )


if __name__ == "__main__":
    run()
