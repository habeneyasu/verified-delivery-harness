"""Start the harness's front door.

    uv run python -m harness.main

Reads settings from .env and the environment (harness/config.py), then
serves the signed MCP app on 0.0.0.0:$PORT so the tunnel (and later the
sandbox) can reach it. Every request except /health must be signed, so
listening on all interfaces exposes nothing without the secret.
"""

from __future__ import annotations

import logging
import sys

import uvicorn

from harness.config import ConfigError, load_settings
from harness.front_door import HARNESS_NAME, HARNESS_VERSION, build_app

log = logging.getLogger("harness.main")


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s")

    try:
        settings = load_settings()
    except ConfigError as exc:
        log.error("not starting: %s", exc)
        return 2

    log.info(
        "starting %s %s on 0.0.0.0:%d | public host: %s | db: %s | kill switch: %s",
        HARNESS_NAME,
        HARNESS_VERSION,
        settings.port,
        settings.public_host or "(none: local only)",
        settings.db_path,
        "ON" if settings.kill_switch_on() else "off",
    )
    uvicorn.run(
        build_app(settings),
        host="0.0.0.0",
        port=settings.port,
        log_level="info",
        timeout_graceful_shutdown=30,  # on stop, let in-flight deliveries finish
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
