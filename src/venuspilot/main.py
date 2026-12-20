"""Main entrypoint for the VenusPilot strategic controller container."""

from __future__ import annotations

import logging

import uvicorn

from venuspilot.api import create_app
from venuspilot.config import load_settings
from venuspilot.logging_utils import configure_logging
from venuspilot.scheduler import VenusPilotEngine

logger = logging.getLogger("venuspilot.main")


def run() -> None:
    settings = load_settings()
    log_handler = configure_logging(
        settings.log_level,
        secrets=(settings.api.webhook_secret, settings.homey.api_key),
    )
    try:
        engine = VenusPilotEngine(settings, log_handler=log_handler)
        app = create_app(engine, manage_lifecycle=True)
        uvicorn.run(
            app,
            host=settings.api.host,
            port=settings.api.port,
            log_level=settings.log_level.lower(),
            access_log=False,
        )
    except Exception:
        logger.exception("Fatal unhandled error in VenusPilot main process")
        raise


if __name__ == "__main__":
    run()
