# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Customation AS
"""The SQS poll loop: receive, evaluate, publish, delete.

Message lifecycle (mirrors the gnubg service's dispatcher semantics):

  * decodes cleanly + evaluates      -> publish success event, delete
  * decodes cleanly + engine fails   -> publish failure event, delete
  * decodes cleanly + times out      -> publish failure event ("Timeout"), delete
  * cannot be decoded (poison)       -> log, delete
  * event publish itself fails       -> DO NOT delete; the message
    redelivers after the visibility timeout and the evaluation coalesces
    or re-runs. Publishing is the only step whose failure leaves the
    message on the queue.

Long evaluations (rollouts run minutes) are kept invisible by a
per-message visibility heartbeat that extends the timeout while the
evaluation runs — without it the message would redeliver mid-eval and a
second worker would burn the same CPU.
"""

from __future__ import annotations

import logging
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import boto3

from .coalescing import InFlightCoalescer
from .config import WorkerConfig
from .contracts import (
    ATTR_CAUSATION_ID,
    ATTR_MESSAGE_TYPE,
    ATTR_TIMESTAMP,
    ATTR_USER_ID,
    ERROR_TIMEOUT,
    AnalyzeMove,
    EvaluateCube,
    EvaluateMoves,
    EvaluatePosition,
    EvaluationCommand,
    EvaluationEvent,
    EVENT_MODEL_BY_COMMAND_TYPE,
    caused_by,
)
from .engine import BgSageEngine, EngineConfigError, EvaluationTimeout
from .envelope import build_attributes, decode_message, encode_body, event_type_name
from .gnubg_ids import GnubgIdError
from . import observability as obs

log = logging.getLogger(__name__)


class Worker:
    def __init__(self, config: WorkerConfig, engine: BgSageEngine):
        self._config = config
        self._engine = engine
        self._coalescer = InFlightCoalescer()
        self._stopping = threading.Event()

        self._sqs = boto3.client(
            "sqs",
            endpoint_url=config.sqs_endpoint,
            region_name=config.region,
            aws_access_key_id=config.sqs_access_key,
            aws_secret_access_key=config.sqs_secret_key,
        )
        self._sns = boto3.client(
            "sns",
            endpoint_url=config.sns_endpoint,
            region_name=config.region,
            aws_access_key_id=config.sns_access_key,
            aws_secret_access_key=config.sns_secret_key,
        )
        self._executor = ThreadPoolExecutor(
            max_workers=config.max_parallel_evaluations,
            thread_name_prefix="eval",
        )

    # ------------------------------------------------------------------
    # Topology verification (fail fast before polling)
    # ------------------------------------------------------------------

    def verify_topology(self) -> None:
        """Prove the queue and topic exist before consuming anything.

        Mirrors the .NET MessagingTopologyVerifier: a worker pointed at a
        missing queue must abort startup, not poll an error loop.
        """
        try:
            self._sqs.get_queue_attributes(
                QueueUrl=self._config.commands_queue_url,
                AttributeNames=["QueueArn"],
            )
        except Exception as ex:
            log.error("Commands queue %s is unreachable: %s",
                      self._config.commands_queue_url, ex)
            raise
        try:
            self._sns.get_topic_attributes(TopicArn=self._config.events_topic_arn)
        except Exception as ex:
            log.error("Events topic %s is unreachable: %s",
                      self._config.events_topic_arn, ex)
            raise
        log.info("Topology verified: queue=%s topic=%s",
                 self._config.commands_queue_url, self._config.events_topic_arn)

    # ------------------------------------------------------------------
    # Main loop
    # ------------------------------------------------------------------

    def stop(self) -> None:
        self._stopping.set()

    def run(self) -> None:
        log.info("Polling %s (max %d in flight)",
                 self._config.commands_queue_url, self._config.max_parallel_evaluations)
        while not self._stopping.is_set():
            # Never receive more than we can start immediately: a message
            # waiting for an executor slot has no visibility heartbeat and
            # would redeliver to another worker while queued here.
            batch_size = min(self._config.max_messages,
                             self._config.max_parallel_evaluations)
            try:
                response = self._sqs.receive_message(
                    QueueUrl=self._config.commands_queue_url,
                    MaxNumberOfMessages=batch_size,
                    WaitTimeSeconds=self._config.wait_time_seconds,
                    MessageAttributeNames=["All"],
                    VisibilityTimeout=self._config.visibility_timeout_seconds,
                )
            except Exception as ex:
                log.error("Error polling SQS queue: %s", ex, exc_info=True)
                self._stopping.wait(5.0)
                continue

            futures = [
                self._executor.submit(self._process_message, message)
                for message in response.get("Messages", [])
            ]
            # Wait for this batch before receiving again: in-flight work
            # already saturates the executor, and re-receiving while full
            # would only stall messages invisibly in the local queue.
            for future in futures:
                try:
                    future.result()
                except Exception as ex:
                    # _process_message handles its own failures; anything
                    # escaping is a worker bug worth a loud log, but never
                    # a loop-killer.
                    log.error("Unhandled error processing message: %s", ex, exc_info=True)

        self._executor.shutdown(wait=True)
        log.info("Worker stopped")

    # ------------------------------------------------------------------
    # Per-message processing
    # ------------------------------------------------------------------

    def _process_message(self, message: dict[str, Any]) -> None:
        receipt_handle = message["ReceiptHandle"]
        attributes = {
            name: value.get("StringValue")
            for name, value in (message.get("MessageAttributes") or {}).items()
            if value.get("StringValue") is not None
        }

        decoded = decode_message(message.get("Body", ""), attributes)
        if decoded.error is not None:
            log.warning("Skipping message %s: %s", message.get("MessageId"), decoded.error)
            obs.POISON_MESSAGES.inc()
            self._delete(receipt_handle)
            return

        command = decoded.command
        assert command is not None
        command_type_name = decoded.message_type_name or type(command).__name__

        heartbeat = _VisibilityHeartbeat(
            self._sqs,
            self._config.commands_queue_url,
            receipt_handle,
            self._config.visibility_timeout_seconds,
            self._config.visibility_heartbeat_seconds,
        )
        heartbeat.start()
        started = time.monotonic()
        log.info("Recv %s Cmd=%s Corr=%s Engine=%s Pos=%s Match=%s",
                 command_type_name, command.message_id, command.correlation_id,
                 command.engine_id, command.gnubg_position_id,
                 command.gnubg_match_id or "<none>")
        try:
            event = self._evaluate(command, command_type_name)
            elapsed_ms = (time.monotonic() - started) * 1000.0
            log.info("Done %s Cmd=%s Corr=%s Success=%s in %.0f ms",
                     command_type_name, command.message_id, command.correlation_id,
                     event.success, elapsed_ms)
        finally:
            heartbeat.stop()

        # Publish, then delete. A publish failure leaves the message for
        # redelivery — losing a result event silently is the one thing
        # this worker must never do.
        try:
            self._publish(event)
        except Exception as ex:
            log.error("Failed to publish %s for Cmd=%s — leaving message for redelivery: %s",
                      type(event).__name__, command.message_id, ex, exc_info=True)
            return

        self._delete(receipt_handle)

    def _evaluate(self, command: EvaluationCommand, command_type_name: str) -> EvaluationEvent:
        key = _coalescing_key(command)
        timer = obs.EVALUATION_SECONDS.labels(command_type_name).time()
        obs.IN_FLIGHT.inc()
        try:
            with timer:
                event_template = self._coalescer.run(key, lambda: self._run_engine(command))
            obs.EVALUATIONS.labels(command_type_name, obs.OUTCOME_SUCCESS).inc()
            return _restamp(event_template, command)
        except EvaluationTimeout as ex:
            log.warning("Timeout %s Cmd=%s: %s", command_type_name, command.message_id, ex)
            obs.EVALUATIONS.labels(command_type_name, obs.OUTCOME_TIMEOUT).inc()
            return self._failure_event(command, ERROR_TIMEOUT)
        except (GnubgIdError, EngineConfigError, ValueError) as ex:
            log.error("Fail %s Cmd=%s: %s", command_type_name, command.message_id, ex)
            obs.EVALUATIONS.labels(command_type_name, obs.OUTCOME_FAILURE).inc()
            return self._failure_event(command, str(ex))
        except Exception as ex:
            log.error("Fail %s Cmd=%s: %s", command_type_name, command.message_id, ex,
                      exc_info=True)
            obs.EVALUATIONS.labels(command_type_name, obs.OUTCOME_FAILURE).inc()
            return self._failure_event(command, str(ex))
        finally:
            obs.IN_FLIGHT.dec()

    def _run_engine(self, command: EvaluationCommand) -> EvaluationEvent:
        if isinstance(command, EvaluateMoves):
            return self._engine.evaluate_moves(command)
        if isinstance(command, AnalyzeMove):
            return self._engine.analyze_move(command)
        if isinstance(command, EvaluateCube):
            return self._engine.evaluate_cube(command)
        if isinstance(command, EvaluatePosition):
            return self._engine.evaluate_position(command)
        raise EngineConfigError(f"No engine dispatch for {type(command).__name__}")

    @staticmethod
    def _failure_event(command: EvaluationCommand, error: str) -> EvaluationEvent:
        event_model = EVENT_MODEL_BY_COMMAND_TYPE[type(command)]
        return caused_by(event_model, command, Success=False, Error=error)

    def _publish(self, event: EvaluationEvent) -> None:
        type_name = event_type_name(event)
        self._sns.publish(
            TopicArn=self._config.events_topic_arn,
            Message=encode_body(event),
            MessageAttributes={
                name: {"DataType": "String", "StringValue": value}
                for name, value in build_attributes(type_name, event).items()
            },
        )

    def _delete(self, receipt_handle: str) -> None:
        try:
            self._sqs.delete_message(
                QueueUrl=self._config.commands_queue_url,
                ReceiptHandle=receipt_handle,
            )
        except Exception as ex:
            # The visibility timeout will re-expose the message; the
            # coalescer absorbs the duplicate run. Log loudly regardless.
            log.error("Failed to delete message: %s", ex, exc_info=True)


def _coalescing_key(command: EvaluationCommand) -> tuple:
    """Identical questions share one engine run.

    Type + position + match context + engine + depth (+ dice/move where
    applicable) — the same identity the persistence layer keys rows on.
    """
    key: tuple = (
        type(command).__name__,
        command.gnubg_position_id,
        command.gnubg_match_id,
        command.engine_id,
        command.plies,
    )
    if isinstance(command, (EvaluateMoves, AnalyzeMove)):
        dice = (command.dice1, command.dice2)
        key += (min(dice), max(dice))
    if isinstance(command, AnalyzeMove):
        key += (command.move,)
    return key


def _restamp(event_template: EvaluationEvent, command: EvaluationCommand) -> EvaluationEvent:
    """Give a (possibly coalesced) result the asking command's identity.

    The engine produced the event for the leader command; followers get a
    copy re-stamped with their own conversation ids. For the leader this
    is an identity-preserving rebuild of the same values.
    """
    event_model = type(event_template)
    payload = event_template.model_dump(by_alias=True)
    for transport_field in ("MessageId", "CorrelationId", "CausationId", "UserId",
                            "TenantId", "Timestamp", "CommandId",
                            "GnubgPositionId", "GnubgMatchId", "EngineId",
                            "Plies", "MatchId"):
        payload.pop(transport_field, None)
    payload.pop("Success", None)
    return caused_by(event_model, command, Success=event_template.success, **payload)


class _VisibilityHeartbeat:
    """Extends a message's visibility while its evaluation runs."""

    def __init__(self, sqs, queue_url: str, receipt_handle: str,
                 visibility_timeout: int, interval: int):
        self._sqs = sqs
        self._queue_url = queue_url
        self._receipt_handle = receipt_handle
        self._visibility_timeout = visibility_timeout
        self._interval = interval
        self._stopped = threading.Event()
        self._thread = threading.Thread(target=self._beat, name="visibility", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stopped.set()
        self._thread.join(timeout=2.0)

    def _beat(self) -> None:
        while not self._stopped.wait(self._interval):
            try:
                self._sqs.change_message_visibility(
                    QueueUrl=self._queue_url,
                    ReceiptHandle=self._receipt_handle,
                    VisibilityTimeout=self._visibility_timeout,
                )
            except Exception as ex:
                # A failed extension is survivable (the message may
                # redeliver and coalesce); a silent one is not.
                log.warning("Visibility heartbeat failed: %s", ex)
