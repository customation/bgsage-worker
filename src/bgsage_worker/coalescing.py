# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Customation AS
"""In-flight evaluation dedup.

N parallel commands asking the identical question spawn one engine run;
followers wait on the leader's result. No TTL and no result cache — the
map only ever holds evaluations that are currently running, mirroring the
gnubg service's coalescing decorator. Each command still gets its own
result event (its own MessageId/CausationId); only the engine work is
shared.
"""

from __future__ import annotations

import logging
import threading
from concurrent.futures import Future
from typing import Callable, TypeVar

log = logging.getLogger(__name__)

T = TypeVar("T")


class InFlightCoalescer:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._in_flight: dict[tuple, Future] = {}

    def run(self, key: tuple, work: Callable[[], T]) -> T:
        """Run `work` for `key`, or wait for the identical run in flight.

        The leader executes and settles the shared future; followers block
        on it. A leader's exception propagates to every waiter — they all
        asked the same question and get the same answer.
        """
        with self._lock:
            existing = self._in_flight.get(key)
            if existing is not None:
                leader = False
                future = existing
            else:
                leader = True
                future = Future()
                self._in_flight[key] = future

        if not leader:
            log.debug("Coalesced duplicate evaluation %s onto in-flight run", key)
            return future.result()

        try:
            result = work()
        except BaseException as ex:
            future.set_exception(ex)
            raise
        finally:
            with self._lock:
                self._in_flight.pop(key, None)
        future.set_result(result)
        return result
