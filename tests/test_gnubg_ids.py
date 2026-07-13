# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Customation AS
import random

import pytest

from bgsage_worker.gnubg_ids import (
    CUBE_OWNER_CENTERED,
    CUBE_OWNER_OPPONENT,
    CUBE_OWNER_PLAYER,
    GnubgIdError,
    MatchContext,
    decode_match_id,
    decode_position_id,
    encode_match_id,
    encode_position_id,
    position_id_storage_bytes,
)

STARTING_BOARD = [0, -2, 0, 0, 0, 0, 5, 0, 3, 0, 0, 0, -5,
                  5, 0, 0, 0, -3, 0, -5, 0, 0, 0, 0, 2, 0]

# The canonical GnuBG starting-position id (gnubg manual, universally known).
STARTING_POSITION_ID = "4HPwATDgc/ABMA"


class TestPositionId:
    def test_starting_position_decodes(self):
        assert decode_position_id(STARTING_POSITION_ID) == STARTING_BOARD

    def test_starting_position_encodes(self):
        assert encode_position_id(STARTING_BOARD) == STARTING_POSITION_ID

    def test_round_trip_random_legal_boards(self):
        rng = random.Random(4711)
        for _ in range(200):
            board = _random_board(rng)
            assert decode_position_id(encode_position_id(board)) == board

    def test_storage_bytes_are_ten(self):
        assert len(position_id_storage_bytes(STARTING_POSITION_ID)) == 10

    def test_wrong_length_rejected(self):
        with pytest.raises(GnubgIdError):
            decode_position_id("4HPwATDgc/ABM")

    def test_garbage_rejected(self):
        with pytest.raises(GnubgIdError):
            decode_position_id("!!!!!!!!!!!!!!")


def _random_board(rng: random.Random) -> list[int]:
    """A random legal-ish position: 0-15 checkers per side, no shared points."""
    board = [0] * 26
    for sign, bar_index in ((1, 25), (-1, 0)):
        remaining = rng.randint(0, 15)
        bar = rng.randint(0, min(remaining, 3))
        board[bar_index] = bar
        remaining -= bar
        while remaining > 0:
            point = rng.randint(1, 24)
            if board[point] * sign < 0:
                continue
            count = rng.randint(1, min(remaining, 5))
            board[point] += sign * count
            remaining -= count
    return board


class TestMatchId:
    def test_money_game_defaults(self):
        # Encoded from a money context and decoded back, field by field.
        context = MatchContext(
            cube_value=1, cube_owner=CUBE_OWNER_CENTERED, mover=1,
            crawford=False, jacoby=True, match_length=0,
            mover_score=0, opponent_score=0, die1=0, die2=0,
            doubled=False, game_state=1, resigned=0, turn=1)
        decoded = decode_match_id(encode_match_id(context))
        assert decoded == context
        assert decoded.is_money
        assert decoded.away1 == 0 and decoded.away2 == 0

    def test_match_context_with_cube(self):
        # 7-point match, mover (player 0) leads 3-1, owns a 4-cube.
        context = MatchContext(
            cube_value=4, cube_owner=CUBE_OWNER_PLAYER, mover=0,
            crawford=False, jacoby=False, match_length=7,
            mover_score=3, opponent_score=1, die1=5, die2=2,
            doubled=False, game_state=1, resigned=0, turn=0)
        decoded = decode_match_id(encode_match_id(context))
        assert decoded == context
        assert decoded.away1 == 4
        assert decoded.away2 == 6

    def test_opponent_owned_cube_flips_with_mover(self):
        context = MatchContext(
            cube_value=2, cube_owner=CUBE_OWNER_OPPONENT, mover=1,
            crawford=False, jacoby=False, match_length=5,
            mover_score=2, opponent_score=4, die1=0, die2=0,
            doubled=False, game_state=1, resigned=0, turn=1)
        decoded = decode_match_id(encode_match_id(context))
        assert decoded.cube_owner == CUBE_OWNER_OPPONENT
        assert decoded.mover == 1

    def test_crawford_round_trip(self):
        context = MatchContext(
            cube_value=1, cube_owner=CUBE_OWNER_CENTERED, mover=0,
            crawford=True, jacoby=False, match_length=9,
            mover_score=8, opponent_score=5, die1=0, die2=0,
            doubled=False, game_state=1, resigned=0, turn=0)
        assert decode_match_id(encode_match_id(context)).crawford is True

    def test_wrong_length_rejected(self):
        with pytest.raises(GnubgIdError):
            decode_match_id("cAgAAAAAAAA")
