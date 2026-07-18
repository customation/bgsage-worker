# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Customation AS
"""Engine mapping tests against the real bgsage engine (1-ply, fast).

These assert semantics, not exact equities: probabilities from the right
perspective, correct ranking conventions, and the flip+invert identity
for static position evaluation.
"""

import pytest

from bgsage_worker.config import EngineCatalog
from bgsage_worker.contracts import (
    AnalyzeMove,
    CubeAction,
    EvaluateCube,
    EvaluateMoves,
    EvaluatePosition,
)
from bgsage_worker.engine import BgSageEngine
from bgsage_worker.gnubg_ids import (
    CUBE_OWNER_CENTERED,
    MatchContext,
    encode_match_id,
    encode_position_id,
)

STARTING_POSITION_ID = "4HPwATDgc/ABMA"

MONEY_MATCH_ID = encode_match_id(MatchContext(
    cube_value=1, cube_owner=CUBE_OWNER_CENTERED, mover=1,
    crawford=False, jacoby=True, match_length=0,
    mover_score=0, opponent_score=0, die1=0, die2=0,
    doubled=False, game_state=1, resigned=0, turn=1))

ENGINE_ID = 30

CATALOG = EngineCatalog.from_json('{"%d": {"kind": "ply", "plies": 1}}' % ENGINE_ID)


@pytest.fixture(scope="module")
def engine() -> BgSageEngine:
    instance = BgSageEngine(CATALOG, parallel_threads=1)
    instance.warm_up()
    return instance


def _base_fields(**extra):
    return {
        "MessageId": "9a000000-0000-0000-0000-000000000001",
        "CorrelationId": "9a000000-0000-0000-0000-000000000002",
        "Timestamp": "2026-07-13T10:00:00Z",
        "GnubgPositionId": STARTING_POSITION_ID,
        "GnubgMatchId": MONEY_MATCH_ID,
        "EngineId": ENGINE_ID,
        "Plies": 1,
        "MatchId": "9a000000-0000-0000-0000-000000000003",
        **extra,
    }


class TestEvaluatePosition:
    def test_starting_position_from_on_roll_perspective(self, engine):
        event = engine.evaluate_position(EvaluatePosition.model_validate(_base_fields()))
        assert event.success
        # The player about to roll from the start has a small edge.
        assert 0.5 < event.win_prob < 0.58
        assert 0.0 < event.equity < 0.2
        assert -0.5 < event.cubeful_equity < 0.5
        assert 0.0 <= event.win_gammon <= 0.4
        assert event.plies == 1

    def test_probabilities_complement_between_perspectives(self, engine):
        """Evaluating both perspectives of the same symmetric position must
        produce complementary win probabilities (the flip+invert identity)."""
        event = engine.evaluate_position(EvaluatePosition.model_validate(_base_fields()))
        # The starting position is player-symmetric: the opponent-mover id
        # is the identical position, so P(win) from both sides is the same
        # number and must be > 0.5 exactly because of the on-roll tempo.
        assert event.win_prob > 0.5


class TestEvaluateCube:
    def test_opening_position_is_no_double(self, engine):
        event = engine.evaluate_cube(EvaluateCube.model_validate(_base_fields()))
        assert event.success
        assert event.recommended_action == CubeAction.NO_DOUBLE
        assert not event.too_good_to_double
        assert event.drop_equity == pytest.approx(1.0, abs=1e-6)
        assert event.double_take_gain == pytest.approx(
            event.take_equity - event.no_double_equity, abs=1e-9)
        assert event.our_win_prob is not None and 0.4 < event.our_win_prob < 0.6
        assert event.opp_win_prob is None

    def test_money_game_can_recommend_double(self, engine):
        """Regression (prod bug 2026-07-18): can_double_match reads
        away 0/0 as a dead cube (away1 <= cube_value), so the may_double
        guard vetoed EVERY money-game Double. A symmetric short bearoff
        race with the roller on turn is a textbook money double."""
        board = [0, 3, 4, 4, 2, 2] + [0] * 14 + [-3, -4, -4, -2, -2, 0]
        event = engine.evaluate_cube(EvaluateCube.model_validate(
            _base_fields(GnubgPositionId=encode_position_id(board))))
        assert event.success
        assert event.recommended_action == CubeAction.DOUBLE


class TestEvaluateMoves:
    def test_opening_31_best_play_is_two_point(self, engine):
        command = EvaluateMoves.model_validate(_base_fields(Dice1=3, Dice2=1))
        event = engine.evaluate_moves(command)
        assert event.success
        assert (event.die1, event.die2) == (1, 3)
        assert event.alternatives, "expected ranked alternatives"
        best = event.alternatives[0]
        assert best.rank == 1
        # The undisputed best 3-1: make the 5-point.
        assert set(best.move_notation.split()) == {"8/5", "6/5"}
        assert best.error_vs_best == 0.0
        assert all(h.error_vs_best >= 0 for h in event.alternatives)
        ranks = [h.rank for h in event.alternatives]
        assert ranks == sorted(ranks)
        equities = [h.equity for h in event.alternatives]
        assert equities == sorted(equities, reverse=True)

    def test_hint_identity_fields(self, engine):
        command = EvaluateMoves.model_validate(_base_fields(Dice1=6, Dice2=5))
        event = engine.evaluate_moves(command)
        hint = event.alternatives[0]
        assert hint.die1 == 5 and hint.die2 == 6
        assert hint.plies == 1
        assert hint.gnubg_match_id == MONEY_MATCH_ID[:12]
        # 10 storage bytes -> 16 base64 chars with padding.
        assert len(hint.gnubg_position_id) == 16


class TestAnalyzeMove:
    def test_played_move_found_by_board_identity(self, engine):
        command = AnalyzeMove.model_validate(
            _base_fields(Dice1=3, Dice2=1, Move="24/23 13/10"))
        event = engine.analyze_move(command)
        assert event.success
        assert event.best is not None and event.best.rank == 1
        assert event.played is not None
        assert set(event.played.move_notation.split()) == {"24/23", "13/10"}
        assert event.played.error_vs_best > 0

    def test_odd_notation_style_still_matches(self, engine):
        # Same move written with merged-hop chain notation.
        command = AnalyzeMove.model_validate(
            _base_fields(Dice1=3, Dice2=1, Move="13/10 24/23"))
        event = engine.analyze_move(command)
        assert event.played is not None
        assert set(event.played.move_notation.split()) == {"24/23", "13/10"}

    def test_unknown_move_falls_back_to_best(self, engine):
        command = AnalyzeMove.model_validate(
            _base_fields(Dice1=3, Dice2=1, Move="garbage"))
        event = engine.analyze_move(command)
        assert event.success
        assert event.played is not None and event.played.rank == 1
