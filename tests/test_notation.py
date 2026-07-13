# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Customation AS
import pytest

from bgsage_worker.engine import apply_move_notation, normalize_notation
from bgsage_worker.gnubg_ids import decode_position_id, encode_position_id

STARTING_BOARD = [0, -2, 0, 0, 0, 0, 5, 0, 3, 0, 0, 0, -5,
                  5, 0, 0, 0, -3, 0, -5, 0, 0, 0, 0, 2, 0]


class TestNormalizeNotation:
    def test_plain_parts_unchanged(self):
        assert normalize_notation("13/8 6/1") == "13/8 6/1"

    def test_hit_star_stripped(self):
        assert normalize_notation("bar/20*") == "bar/20"

    def test_group_expanded(self):
        assert normalize_notation("6/off(2)") == "6/off 6/off"

    def test_chain_flattened(self):
        assert normalize_notation("24/22*/16") == "24/22 22/16"

    def test_case_lowered(self):
        assert normalize_notation("Bar/20 6/Off") == "bar/20 6/off"


class TestApplyMoveNotation:
    def test_opening_31(self):
        result = apply_move_notation(STARTING_BOARD, "8/5 6/5")
        assert result[8] == 2
        assert result[6] == 4
        assert result[5] == 2

    def test_hit_sends_blot_to_bar(self):
        board = list(STARTING_BOARD)
        board[5] = -1   # opposing blot on our 5-point
        board[1] = -1   # keep 15 checkers by trimming the anchor
        result = apply_move_notation(board, "8/5*")
        assert result[5] == 1
        assert result[0] == 1  # opponent bar

    def test_bar_entry(self):
        board = list(STARTING_BOARD)
        board[24] = 1
        board[25] = 1  # one checker moved from 24 onto the bar
        result = apply_move_notation(board, "bar/22")
        assert result[25] == 0
        assert result[22] == 1

    def test_bear_off(self):
        board = [0] * 26
        board[6] = 2
        board[1] = -2
        result = apply_move_notation(board, "6/off(2)")
        assert result[6] == 0

    def test_chain_with_intermediate_hit(self):
        board = list(STARTING_BOARD)
        board[20] = -1
        board[1] = -1
        result = apply_move_notation(board, "24/20*/15")
        assert result[15] == 1
        assert result[20] == 0
        assert result[0] == 1

    def test_group_repeat(self):
        result = apply_move_notation(STARTING_BOARD, "13/9(2)")
        assert result[13] == 3
        assert result[9] == 2

    def test_illegal_lift_rejected(self):
        with pytest.raises(ValueError):
            apply_move_notation(STARTING_BOARD, "2/1")

    def test_round_trips_through_position_ids(self):
        moved = apply_move_notation(STARTING_BOARD, "24/18 13/11")
        assert decode_position_id(encode_position_id(moved)) == moved
