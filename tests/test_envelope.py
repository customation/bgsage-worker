# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Customation AS
import base64
import gzip
import json
from datetime import datetime, timezone

from bgsage_worker.contracts import (
    ATTR_CONTENT_ENCODING,
    ATTR_MESSAGE_TYPE,
    COMMAND_TYPE_EVALUATE_MOVES,
    COMMAND_TYPE_EVALUATE_POSITION,
    EVENT_TYPE_POSITION_EVALUATED,
    CONTENT_ENCODING_GZIP,
    EvaluateMoves,
    EvaluatePosition,
    PositionEvaluated,
    caused_by,
)
from bgsage_worker.envelope import (
    build_attributes,
    decode_message,
    encode_body,
    event_type_name,
    to_wire_json,
)

COMMAND_JSON = {
    "MessageId": "3d1f8f9d-53ba-45ba-9a6d-1a4a13a1a001",
    "CorrelationId": "3d1f8f9d-53ba-45ba-9a6d-1a4a13a1a002",
    "CausationId": "3d1f8f9d-53ba-45ba-9a6d-1a4a13a1a003",
    "UserId": "3d1f8f9d-53ba-45ba-9a6d-1a4a13a1a004",
    "Timestamp": "2026-07-13T10:20:30.1234567Z",
    "TenantId": "00000000-0000-0000-0000-000000000000",
    "GnubgPositionId": "4HPwATDgc/ABMA",
    "GnubgMatchId": "cAgAAAAAAAAA",
    "EngineId": 30,
    "Plies": 1,
    "MatchId": "3d1f8f9d-53ba-45ba-9a6d-1a4a13a1a005",
}


class TestDecode:
    def test_plain_json_direct_sqs(self):
        result = decode_message(
            json.dumps(COMMAND_JSON),
            {ATTR_MESSAGE_TYPE: COMMAND_TYPE_EVALUATE_POSITION},
        )
        assert result.error is None
        assert isinstance(result.command, EvaluatePosition)
        assert result.command.engine_id == 30
        assert result.command.gnubg_position_id == "4HPwATDgc/ABMA"

    def test_seven_digit_dotnet_timestamp_parses(self):
        result = decode_message(
            json.dumps(COMMAND_JSON),
            {ATTR_MESSAGE_TYPE: COMMAND_TYPE_EVALUATE_POSITION},
        )
        assert result.command.timestamp.year == 2026

    def test_gzipped_body(self):
        body = base64.b64encode(
            gzip.compress(json.dumps({**COMMAND_JSON, "Dice1": 3, "Dice2": 1}).encode())
        ).decode()
        result = decode_message(
            body,
            {
                ATTR_MESSAGE_TYPE: COMMAND_TYPE_EVALUATE_MOVES,
                ATTR_CONTENT_ENCODING: CONTENT_ENCODING_GZIP,
            },
        )
        assert result.error is None
        assert isinstance(result.command, EvaluateMoves)
        assert (result.command.dice1, result.command.dice2) == (3, 1)

    def test_sns_fanout_envelope(self):
        inner = json.dumps(COMMAND_JSON)
        envelope = json.dumps({
            "Type": "Notification",
            "Message": inner,
            "MessageAttributes": {
                ATTR_MESSAGE_TYPE: {"Type": "String", "Value": COMMAND_TYPE_EVALUATE_POSITION},
            },
        })
        result = decode_message(envelope, {})
        assert result.error is None
        assert isinstance(result.command, EvaluatePosition)

    def test_missing_type_attribute(self):
        result = decode_message(json.dumps(COMMAND_JSON), {})
        assert result.command is None
        assert "MessageType" in result.error

    def test_unknown_type(self):
        result = decode_message(
            json.dumps(COMMAND_JSON), {ATTR_MESSAGE_TYPE: "Some.Other.Type"})
        assert result.command is None
        assert "Unknown message type" in result.error

    def test_unsupported_encoding(self):
        result = decode_message(
            json.dumps(COMMAND_JSON),
            {ATTR_MESSAGE_TYPE: COMMAND_TYPE_EVALUATE_POSITION,
             ATTR_CONTENT_ENCODING: "zstd"})
        assert result.command is None
        assert "Unsupported" in result.error

    def test_extra_fields_ignored(self):
        result = decode_message(
            json.dumps({**COMMAND_JSON, "FutureField": 42}),
            {ATTR_MESSAGE_TYPE: COMMAND_TYPE_EVALUATE_POSITION})
        assert result.error is None


def _command() -> EvaluatePosition:
    return EvaluatePosition.model_validate(COMMAND_JSON)


class TestEncode:
    def test_round_trip_through_gzip(self):
        event = caused_by(PositionEvaluated, _command(), Success=True,
                          Equity=0.123, WinProb=0.5)
        inflated = gzip.decompress(base64.b64decode(encode_body(event))).decode()
        parsed = json.loads(inflated)
        assert parsed["Equity"] == 0.123
        assert parsed["CorrelationId"] == COMMAND_JSON["CorrelationId"]
        assert parsed["CausationId"] == COMMAND_JSON["MessageId"]
        assert parsed["CommandId"] == COMMAND_JSON["MessageId"]

    def test_timestamps_use_z_suffix(self):
        event = caused_by(PositionEvaluated, _command(), Success=True)
        parsed = json.loads(to_wire_json(event))
        assert parsed["Timestamp"].endswith("Z")
        assert "+" not in parsed["Timestamp"]

    def test_attributes_carry_full_type_name(self):
        event = caused_by(PositionEvaluated, _command(), Success=True)
        attrs = build_attributes(event_type_name(event), event)
        assert attrs[ATTR_MESSAGE_TYPE] == EVENT_TYPE_POSITION_EVALUATED
        assert attrs[ATTR_CONTENT_ENCODING] == CONTENT_ENCODING_GZIP
        assert attrs["CausationId"] == COMMAND_JSON["MessageId"]
