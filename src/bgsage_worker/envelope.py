# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Customation AS
"""Encode/decode for the GammonBase Scaleway bus wire format.

Mirrors Customation.Messaging.Scaleway's ScalewayMessagePayload (encode)
and ScalewayMessageEnvelope (decode). The round-trip symmetry there is a
contract: if either side changes the pipeline, both must move together —
that now includes this file.

Two transport shapes arrive on the commands queue:
  1. Direct SQS from the Web's command publisher: the body is plain JSON,
     attributes ride as SQS message attributes, no ContentEncoding.
  2. Direct SQS from a ScalewayMessageBus.Send: the body is
     base64(gzip(JSON)) with ContentEncoding=gzip in the attributes.

Published events go to SNS as base64(gzip(JSON)) with the canonical
attribute set, exactly like ScalewayMessagePayload.BuildAttributes.
"""

from __future__ import annotations

import base64
import gzip
import json
import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Mapping, Optional

from .contracts import (
    ATTR_CAUSATION_ID,
    ATTR_CONTENT_ENCODING,
    ATTR_MESSAGE_TYPE,
    ATTR_TENANT_ID,
    ATTR_TIMESTAMP,
    ATTR_USER_ID,
    COMMAND_TYPES,
    CONTENT_ENCODING_GZIP,
    EVENT_TYPE_BY_MODEL,
    EvaluationCommand,
    EvaluationEvent,
)

log = logging.getLogger(__name__)


def _wire_datetime(value: datetime) -> str:
    """Format a datetime the way System.Text.Json writes DateTime.UtcNow.

    .NET emits an ISO 8601 string with a 'Z' suffix. Emitting '+00:00'
    instead would round-trip as DateTimeKind.Local on the .NET side and
    silently shift persisted timestamps — so the 'Z' form is mandatory,
    not cosmetic.
    """
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    value = value.astimezone(timezone.utc)
    # System.Text.Json trims trailing fractional zeros (whole seconds get
    # no fraction at all); match it so both serializers emit identical text.
    fraction = f"{value.microsecond:06d}".rstrip("0")
    base = value.strftime("%Y-%m-%dT%H:%M:%S")
    return f"{base}.{fraction}Z" if fraction else f"{base}Z"


def _json_default(value: Any) -> Any:
    if isinstance(value, datetime):
        return _wire_datetime(value)
    raise TypeError(f"Cannot serialize {type(value).__name__} to wire JSON")


def to_wire_json(message: EvaluationCommand | EvaluationEvent) -> str:
    """Serialize a message to the PascalCase JSON document the bus carries."""
    data = message.model_dump(by_alias=True, mode="python")
    return json.dumps(data, default=_json_default, separators=(",", ":"))


def encode_body(message: EvaluationEvent) -> str:
    """JSON -> gzip -> base64, mirroring ScalewayMessagePayload.EncodeBody."""
    raw = to_wire_json(message).encode("utf-8")
    return base64.b64encode(gzip.compress(raw, compresslevel=1)).decode("ascii")


def build_attributes(message_type_name: str, message: EvaluationEvent) -> dict[str, str]:
    """The canonical attribute set every published message carries."""
    return {
        ATTR_MESSAGE_TYPE: message_type_name,
        ATTR_CAUSATION_ID: message.causation_id,
        ATTR_USER_ID: message.user_id,
        ATTR_TENANT_ID: message.tenant_id,
        ATTR_TIMESTAMP: _wire_datetime(message.timestamp),
        ATTR_CONTENT_ENCODING: CONTENT_ENCODING_GZIP,
    }


def event_type_name(event: EvaluationEvent) -> str:
    return EVENT_TYPE_BY_MODEL[type(event)]


@dataclass(frozen=True)
class DecodeResult:
    """Outcome of decoding one SQS message.

    Exactly one of (command, error) is set. message_type_name is populated
    whenever the attribute was present, even on failures, for diagnostics.
    """

    command: Optional[EvaluationCommand]
    message_type_name: Optional[str]
    error: Optional[str]


def decode_message(
    raw_body: str,
    sqs_attributes: Mapping[str, str],
) -> DecodeResult:
    """Decode a raw SQS body + attribute map into a command instance.

    Mirrors ScalewayMessageEnvelope.Decode, including its failure taxonomy:
    every failure path returns a human-readable cause and the caller deletes
    the message (poison messages must not loop forever).
    """
    body = raw_body
    message_type_name = sqs_attributes.get(ATTR_MESSAGE_TYPE)
    content_encoding = sqs_attributes.get(ATTR_CONTENT_ENCODING)

    # SNS fan-out shape: the body is the SNS envelope carrying the payload
    # and attributes inside. Commands normally arrive direct-SQS, but the
    # decoder accepts both shapes like its .NET counterpart.
    if '"Type"' in body and '"Message"' in body:
        try:
            envelope = json.loads(body)
        except json.JSONDecodeError as ex:
            return DecodeResult(None, message_type_name, f"Malformed SNS envelope: {ex}")
        if isinstance(envelope, dict) and "Message" in envelope:
            body = envelope.get("Message") or body
            attrs = envelope.get("MessageAttributes") or {}
            mt = attrs.get(ATTR_MESSAGE_TYPE) or {}
            ce = attrs.get(ATTR_CONTENT_ENCODING) or {}
            message_type_name = mt.get("Value") or message_type_name
            content_encoding = ce.get("Value") or content_encoding

    if not message_type_name:
        return DecodeResult(None, None, f"{ATTR_MESSAGE_TYPE} attribute missing")

    command_model = COMMAND_TYPES.get(message_type_name)
    if command_model is None:
        return DecodeResult(None, message_type_name, f"Unknown message type: {message_type_name}")

    if content_encoding:
        if content_encoding.lower() != CONTENT_ENCODING_GZIP:
            return DecodeResult(
                None, message_type_name, f"Unsupported {ATTR_CONTENT_ENCODING}: {content_encoding}")
        try:
            body = gzip.decompress(base64.b64decode(body, validate=True)).decode("utf-8")
        except Exception as ex:  # base64 / gzip / utf-8 — all are poison-body causes
            log.error("Failed to inflate gzipped body: %s", ex)
            return DecodeResult(None, message_type_name, f"Body is not valid base64+gzip: {ex}")

    try:
        command = command_model.model_validate_json(body)
    except Exception as ex:
        log.error("Malformed %s payload: %s", message_type_name, ex)
        return DecodeResult(None, message_type_name, f"Malformed JSON payload: {ex}")

    return DecodeResult(command, message_type_name, None)
