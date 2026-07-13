# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Customation AS
"""Entrypoint: config -> engine warm-up -> topology check -> poll loop."""

from __future__ import annotations

import logging
import signal
import sys

from .config import ConfigError, load_config
from .engine import BgSageEngine
from .observability import start_http_server
from .worker import Worker

log = logging.getLogger(__name__)


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        stream=sys.stdout,
    )

    try:
        config = load_config()
    except ConfigError as ex:
        log.error("Configuration error: %s", ex)
        return 2

    start_http_server(config.metrics_port)

    engine = BgSageEngine(config.engines, config.parallel_threads)
    log.info("Warming up analyzers for engines %s", sorted(config.engines.engines))
    engine.warm_up()

    worker = Worker(config, engine)
    worker.verify_topology()

    def request_stop(signum, frame):
        log.info("Received signal %s — stopping after in-flight work", signum)
        worker.stop()

    signal.signal(signal.SIGTERM, request_stop)
    signal.signal(signal.SIGINT, request_stop)

    worker.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
