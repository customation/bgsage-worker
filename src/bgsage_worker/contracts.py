# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Customation AS
"""Wire contracts for the GammonBase evaluation bus.

These models reproduce, as data, the JSON shapes of the GammonBase
evaluation commands and events. The field names on the wire are PascalCase
(System.Text.Json defaults on the publishing side); the models use Python
snake_case internally with explicit aliases so neither side ever guesses.

The authoritative fixtures live in ``tests/fixtures`` and are shared with
the GammonBase repository's contract tests — a change on either side that
breaks round-tripping fails a build instead of silently dropping messages.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import Optional

from pydantic import BaseModel, ConfigDict, Field


# ---------------------------------------------------------------------------
# Message-type names (SQS/SNS MessageType attribute values)
# ---------------------------------------------------------------------------

# Wire names are the SIMPLE .NET type name (Customation.Messaging 1.2+ resolves
# messages by it; the web publisher stamps IMessageTypeRegistry.NameOf). These
# strings ARE the contract; tests/fixtures/wire-names.json pins them and the
# GammonBase repository pins the same list.
COMMAND_TYPE_EVALUATE_POSITION = "EvaluatePosition"
COMMAND_TYPE_EVALUATE_CUBE = "EvaluateCube"
COMMAND_TYPE_EVALUATE_MOVES = "EvaluateMoves"
COMMAND_TYPE_ANALYZE_MOVE = "AnalyzeMove"

EVENT_TYPE_POSITION_EVALUATED = "PositionEvaluated"
EVENT_TYPE_CUBE_EVALUATED = "CubeEvaluated"
EVENT_TYPE_MOVES_EVALUATED = "MovesEvaluated"
EVENT_TYPE_MOVE_ANALYZED = "MoveAnalyzed"

# Pre-1.2 publishers stamped the CLR full name. Commands still in flight from
# old web pods during a rollout are accepted under those names; results are
# only ever published under the simple names above.
LEGACY_COMMAND_NAMESPACE = "GammonBase.Evaluation.Commands."


# ---------------------------------------------------------------------------
# Message attribute names (SQS message attributes / SNS message attributes)
# ---------------------------------------------------------------------------

ATTR_MESSAGE_TYPE = "MessageType"
ATTR_CONTENT_ENCODING = "ContentEncoding"
ATTR_CAUSATION_ID = "CausationId"
ATTR_USER_ID = "UserId"
ATTR_TENANT_ID = "TenantId"
ATTR_TIMESTAMP = "Timestamp"

CONTENT_ENCODING_GZIP = "gzip"


# ---------------------------------------------------------------------------
# CubeAction enum values (GammonBase.Evaluation.ReadModels.CubeAction)
# ---------------------------------------------------------------------------

class CubeAction:
    """Numeric values of the .NET CubeAction enum, serialized as ints."""

    NO_DOUBLE = 0
    DOUBLE = 1
    TAKE = 2
    DROP = 3
    BEAVER = 4


# Error text the .NET handler uses for timed-out evaluations; kept
# identical so downstream consumers see one vocabulary.
ERROR_TIMEOUT = "Timeout"


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


def new_guid() -> str:
    return str(uuid.uuid4())


EMPTY_GUID = "00000000-0000-0000-0000-000000000000"


class _WireModel(BaseModel):
    """Base for all bus messages: PascalCase on the wire, snake_case in code."""

    model_config = ConfigDict(
        populate_by_name=True,
        # Commands may grow fields we don't consume yet; never hard-fail on
        # extras — forward compatibility is part of the contract.
        extra="ignore",
    )


# ---------------------------------------------------------------------------
# Commands (consumed)
# ---------------------------------------------------------------------------

class EvaluationCommand(_WireModel):
    """Fields shared by all four evaluation commands (IEvaluationCommand)."""

    message_id: str = Field(alias="MessageId")
    correlation_id: str = Field(alias="CorrelationId")
    causation_id: str = Field(alias="CausationId", default=EMPTY_GUID)
    user_id: str = Field(alias="UserId", default=EMPTY_GUID)
    timestamp: datetime = Field(alias="Timestamp")
    tenant_id: str = Field(alias="TenantId", default=EMPTY_GUID)
    gnubg_position_id: str = Field(alias="GnubgPositionId")
    gnubg_match_id: str = Field(alias="GnubgMatchId")
    engine_id: int = Field(alias="EngineId")
    # 0 means "use the engine's default depth" (mirrors the .NET handler).
    plies: int = Field(alias="Plies")
    match_id: str = Field(alias="MatchId")


class EvaluatePosition(EvaluationCommand):
    pass


class EvaluateCube(EvaluationCommand):
    pass


class EvaluateMoves(EvaluationCommand):
    dice1: int = Field(alias="Dice1")
    dice2: int = Field(alias="Dice2")


class AnalyzeMove(EvaluationCommand):
    move: str = Field(alias="Move")
    dice1: int = Field(alias="Dice1")
    dice2: int = Field(alias="Dice2")


COMMAND_TYPES = {
    COMMAND_TYPE_EVALUATE_POSITION: EvaluatePosition,
    COMMAND_TYPE_EVALUATE_CUBE: EvaluateCube,
    COMMAND_TYPE_EVALUATE_MOVES: EvaluateMoves,
    COMMAND_TYPE_ANALYZE_MOVE: AnalyzeMove,
}

COMMAND_TYPES.update(
    {LEGACY_COMMAND_NAMESPACE + name: model for name, model in list(COMMAND_TYPES.items())}
)


# ---------------------------------------------------------------------------
# Embedded read model (MoveHint rides inside MovesEvaluated / MoveAnalyzed)
# ---------------------------------------------------------------------------

class MoveHint(_WireModel):
    # byte[] on the .NET side — System.Text.Json writes base64. This is the
    # 10-byte storage form of the position id, NOT the 14-char text id.
    gnubg_position_id: str = Field(alias="GnubgPositionId")
    gnubg_match_id: str = Field(alias="GnubgMatchId")
    die1: int = Field(alias="Die1")
    die2: int = Field(alias="Die2")
    evaluation_engine_id: int = Field(alias="EvaluationEngineId")
    plies: int = Field(alias="Plies")
    rank: int = Field(alias="Rank")
    move_notation: str = Field(alias="MoveNotation")
    equity: float = Field(alias="Equity")
    error_vs_best: float = Field(alias="ErrorVsBest")
    win_prob: float = Field(alias="WinProb")
    win_gammon: float = Field(alias="WinGammon")
    win_backgammon: float = Field(alias="WinBackgammon")
    lose_gammon: float = Field(alias="LoseGammon")
    lose_backgammon: float = Field(alias="LoseBackgammon")
    evaluated_utc: datetime = Field(alias="EvaluatedUtc")


# ---------------------------------------------------------------------------
# Events (published)
# ---------------------------------------------------------------------------

class EvaluationEvent(_WireModel):
    """Fields shared by all four result events."""

    message_id: str = Field(alias="MessageId", default_factory=new_guid)
    correlation_id: str = Field(alias="CorrelationId")
    causation_id: str = Field(alias="CausationId")
    user_id: str = Field(alias="UserId", default=EMPTY_GUID)
    timestamp: datetime = Field(alias="Timestamp", default_factory=utc_now)
    tenant_id: str = Field(alias="TenantId", default=EMPTY_GUID)
    command_id: str = Field(alias="CommandId")
    success: bool = Field(alias="Success")
    error: Optional[str] = Field(alias="Error", default=None)
    gnubg_position_id: str = Field(alias="GnubgPositionId")
    gnubg_match_id: str = Field(alias="GnubgMatchId")
    engine_id: int = Field(alias="EngineId")
    plies: int = Field(alias="Plies")
    match_id: str = Field(alias="MatchId")


class PositionEvaluated(EvaluationEvent):
    equity: float = Field(alias="Equity", default=0.0)
    cubeful_equity: float = Field(alias="CubefulEquity", default=0.0)
    win_prob: float = Field(alias="WinProb", default=0.0)
    win_gammon: float = Field(alias="WinGammon", default=0.0)
    win_backgammon: float = Field(alias="WinBackgammon", default=0.0)
    lose_gammon: float = Field(alias="LoseGammon", default=0.0)
    lose_backgammon: float = Field(alias="LoseBackgammon", default=0.0)


class CubeEvaluated(EvaluationEvent):
    recommended_action: int = Field(alias="RecommendedAction", default=CubeAction.NO_DOUBLE)
    no_double_equity: float = Field(alias="NoDoubleEquity", default=0.0)
    take_equity: float = Field(alias="TakeEquity", default=0.0)
    drop_equity: float = Field(alias="DropEquity", default=0.0)
    double_take_gain: float = Field(alias="DoubleTakeGain", default=0.0)
    double_drop_gain: float = Field(alias="DoubleDropGain", default=0.0)
    too_good_to_double: bool = Field(alias="TooGoodToDouble", default=False)
    cube_efficiency: Optional[float] = Field(alias="CubeEfficiency", default=None)
    our_win_prob: Optional[float] = Field(alias="OurWinProb", default=None)
    our_gammon_prob: Optional[float] = Field(alias="OurGammonProb", default=None)
    our_backgammon_prob: Optional[float] = Field(alias="OurBackgammonProb", default=None)
    opp_win_prob: Optional[float] = Field(alias="OppWinProb", default=None)
    opp_gammon_prob: Optional[float] = Field(alias="OppGammonProb", default=None)
    opp_backgammon_prob: Optional[float] = Field(alias="OppBackgammonProb", default=None)


class MovesEvaluated(EvaluationEvent):
    die1: int = Field(alias="Die1", default=0)
    die2: int = Field(alias="Die2", default=0)
    alternatives: list[MoveHint] = Field(alias="Alternatives", default_factory=list)


class MoveAnalyzed(EvaluationEvent):
    played: Optional[MoveHint] = Field(alias="Played", default=None)
    best: Optional[MoveHint] = Field(alias="Best", default=None)


EVENT_TYPE_BY_MODEL = {
    PositionEvaluated: EVENT_TYPE_POSITION_EVALUATED,
    CubeEvaluated: EVENT_TYPE_CUBE_EVALUATED,
    MovesEvaluated: EVENT_TYPE_MOVES_EVALUATED,
    MoveAnalyzed: EVENT_TYPE_MOVE_ANALYZED,
}

# Which event type answers which command type — used both for the success
# path and for building failure events of the right shape.
EVENT_MODEL_BY_COMMAND_TYPE = {
    EvaluatePosition: PositionEvaluated,
    EvaluateCube: CubeEvaluated,
    EvaluateMoves: MovesEvaluated,
    AnalyzeMove: MoveAnalyzed,
}


def caused_by(event_model: type[EvaluationEvent], command: EvaluationCommand, **fields) -> EvaluationEvent:
    """Build a result event carrying the command's conversation identity.

    Mirrors Customation.Messaging's CausedBy(): fresh MessageId, the
    command's CorrelationId, CausationId = the command's MessageId, and
    UserId/TenantId copied through. Echo fields (position/match/engine/
    plies/match) are stamped from the command exactly like the .NET handler.
    """
    return event_model(
        MessageId=new_guid(),
        CorrelationId=command.correlation_id,
        CausationId=command.message_id,
        UserId=command.user_id,
        TenantId=command.tenant_id,
        Timestamp=utc_now(),
        CommandId=command.message_id,
        GnubgPositionId=command.gnubg_position_id,
        GnubgMatchId=command.gnubg_match_id,
        EngineId=command.engine_id,
        Plies=command.plies,
        MatchId=command.match_id,
        **fields,
    )
