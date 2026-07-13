# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Customation AS
"""Prometheus metrics and the health/metrics HTTP endpoint."""

from __future__ import annotations

import json
import logging
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from prometheus_client import Counter, Gauge, Histogram, generate_latest, CONTENT_TYPE_LATEST

log = logging.getLogger(__name__)

HEALTH_PATH = "/health"
METRICS_PATH = "/metrics"

EVALUATIONS = Counter(
    "bgsage_worker_evaluations_total",
    "Evaluations processed, by command type and outcome",
    ["command_type", "outcome"],
)

EVALUATION_SECONDS = Histogram(
    "bgsage_worker_evaluation_seconds",
    "Wall time of engine evaluations, by command type",
    ["command_type"],
    buckets=(0.01, 0.05, 0.1, 0.5, 1, 5, 15, 60, 300, 1800),
)

COALESCED = Counter(
    "bgsage_worker_coalesced_total",
    "Commands answered from an in-flight identical evaluation",
)

POISON_MESSAGES = Counter(
    "bgsage_worker_poison_messages_total",
    "Messages deleted because they could not be decoded",
)

IN_FLIGHT = Gauge(
    "bgsage_worker_in_flight_evaluations",
    "Evaluations currently running",
)

OUTCOME_SUCCESS = "success"
OUTCOME_FAILURE = "failure"
OUTCOME_TIMEOUT = "timeout"


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802 — BaseHTTPRequestHandler contract
        if self.path == HEALTH_PATH:
            body = json.dumps({"status": "ok"}).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == METRICS_PATH:
            body = generate_latest()
            self.send_response(200)
            self.send_header("Content-Type", CONTENT_TYPE_LATEST)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()

    def log_message(self, format, *args):  # noqa: A002 — stdlib signature
        # Health probes every few seconds are noise at INFO; keep them at DEBUG.
        log.debug("http: " + format, *args)


def start_http_server(port: int) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer(("0.0.0.0", port), _Handler)
    thread = threading.Thread(target=server.serve_forever, name="http", daemon=True)
    thread.start()
    log.info("Serving %s and %s on :%d", HEALTH_PATH, METRICS_PATH, port)
    return server
