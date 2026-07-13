# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Customation AS
#
# The Position ID and Match ID codecs in this file are ports of GNU
# Backgammon's positionid.c (Copyright (C) 1998-2002 Gary Wong, 2000-2014
# the AUTHORS) and matchid.c (Copyright (C) 2002-2003 Joern Thyssen,
# 2004-2013 the AUTHORS), both GPL-3.0-or-later. GPLv3 code is compatible
# with this AGPL-3.0-or-later project under section 13 of both licenses.
"""GnuBG Position ID and Match ID codecs.

GammonBase's wire contract carries positions as the 14-character GnuBG
Position ID and match context as the 12-character GnuBG Match ID — the
canonical internal formats across the platform. bgsage speaks neither, so
this module converts at the engine's edge:

  position id  -> the 26-int bgsage board (mover's perspective)
  match id     -> MatchContext (cube, scores, Crawford, Jacoby, dice)

Both IDs are base64 (standard alphabet, no padding) over little-endian bit
streams. The board inside a position id is always from the perspective of
the player on roll; the produced bgsage board keeps that perspective.
"""

from __future__ import annotations

import base64
from dataclasses import dataclass

POSITION_ID_LENGTH = 14
POSITION_KEY_BYTES = 10
MATCH_ID_LENGTH = 12
MATCH_KEY_BYTES = 9

BOARD_SIZE = 26  # bgsage board: [opp bar, 24 points, mover bar]
POINTS = 24
CHECKERS_PER_PLAYER = 15

# gnubg cube-owner wire values inside the match id (player 0 / player 1 /
# 3 = centered, normalised to -1 by gnubg's decoder).
_CUBE_OWNER_CENTERED = -1

# bgsage cube-owner strings (BgBotAnalyzer's OWNER_MAP keys).
CUBE_OWNER_PLAYER = "player"
CUBE_OWNER_OPPONENT = "opponent"
CUBE_OWNER_CENTERED = "centered"


class GnubgIdError(ValueError):
    """Raised for malformed position or match ids."""


# ---------------------------------------------------------------------------
# Position ID
# ---------------------------------------------------------------------------

def _decode_id(text: str, expected_chars: int, expected_bytes: int, kind: str) -> bytes:
    if len(text) != expected_chars:
        raise GnubgIdError(f"{kind} must be {expected_chars} characters, got {len(text)!r}")
    padding = "=" * (-expected_chars % 4)
    try:
        raw = base64.b64decode(text + padding, validate=True)
    except Exception as ex:
        raise GnubgIdError(f"{kind} is not valid base64: {ex}") from ex
    return raw[:expected_bytes]


def decode_position_id(position_id: str) -> list[int]:
    """Decode a 14-char GnuBG Position ID into a 26-int bgsage board.

    The bit stream (oldPositionFromKey) walks 25 slots per player —
    points 1..24 from each player's own perspective, then that player's
    bar — opponent (anBoard[0]) first, then the mover (anBoard[1]).
    A set bit adds a checker to the current slot; a clear bit advances.
    """
    key = _decode_id(position_id, POSITION_ID_LENGTH, POSITION_KEY_BYTES, "Position id")

    an_board = [[0] * 25, [0] * 25]
    player, slot = 0, 0
    for byte in key:
        for _ in range(8):
            if byte & 1:
                if player >= 2 or slot >= 25:
                    raise GnubgIdError(f"Position id {position_id!r} decodes past the board")
                an_board[player][slot] += 1
            else:
                slot += 1
                if slot == 25:
                    player += 1
                    slot = 0
            byte >>= 1

    board = [0] * BOARD_SIZE
    for point in range(1, POINTS + 1):
        mover = an_board[1][point - 1]
        opponent = an_board[0][POINTS - point]
        if mover and opponent:
            raise GnubgIdError(
                f"Position id {position_id!r} has both players on point {point}")
        board[point] = mover - opponent
    board[25] = an_board[1][24]  # mover's bar
    board[0] = an_board[0][24]   # opponent's bar

    for side, count in (("mover", _mover_checkers(board)), ("opponent", _opponent_checkers(board))):
        if count > CHECKERS_PER_PLAYER:
            raise GnubgIdError(
                f"Position id {position_id!r} decodes to {count} {side} checkers")
    return board


def encode_position_id(board: list[int]) -> str:
    """Encode a 26-int bgsage board back into a 14-char Position ID.

    Exists primarily so tests can prove decode/encode are exact inverses;
    the worker itself only decodes.
    """
    if len(board) != BOARD_SIZE:
        raise GnubgIdError(f"Board must have {BOARD_SIZE} entries, got {len(board)}")

    an_board = [[0] * 25, [0] * 25]
    for point in range(1, POINTS + 1):
        if board[point] > 0:
            an_board[1][point - 1] = board[point]
        elif board[point] < 0:
            an_board[0][POINTS - point] = -board[point]
    an_board[1][24] = board[25]
    an_board[0][24] = board[0]

    bits: list[int] = []
    for player in (0, 1):
        for slot in range(25):
            bits.extend([1] * an_board[player][slot])
            bits.append(0)

    if len(bits) > POSITION_KEY_BYTES * 8:
        raise GnubgIdError("Board does not fit in a position key (too many checkers)")

    key = bytearray(POSITION_KEY_BYTES)
    for index, bit in enumerate(bits):
        if bit:
            key[index // 8] |= 1 << (index % 8)

    return base64.b64encode(bytes(key)).decode("ascii").rstrip("=")


def position_id_storage_bytes(position_id: str) -> bytes:
    """The 10-byte storage form GammonBase persists (and MoveHint carries)."""
    return _decode_id(position_id, POSITION_ID_LENGTH, POSITION_KEY_BYTES, "Position id")


def _mover_checkers(board: list[int]) -> int:
    return board[25] + sum(v for v in board[1:25] if v > 0)


def _opponent_checkers(board: list[int]) -> int:
    return board[0] + sum(-v for v in board[1:25] if v < 0)


# ---------------------------------------------------------------------------
# Match ID
# ---------------------------------------------------------------------------

def _get_bits(key: bytes, bit_pos: int, n_bits: int) -> int:
    value = 0
    for i in range(n_bits):
        j = bit_pos + i
        if key[j // 8] & (1 << (j % 8)):
            value |= 1 << i
    return value


def _set_bits(key: bytearray, bit_pos: int, n_bits: int, value: int) -> None:
    for i in range(n_bits):
        j = bit_pos + i
        if value & (1 << i):
            key[j // 8] |= 1 << (j % 8)


@dataclass(frozen=True)
class MatchContext:
    """The decoded match state, already oriented to the player on roll.

    "Mover" below is gnubg's fMove player — the same player whose
    perspective the accompanying position id uses. away1/away2 follow
    bgsage's convention: away1 is the mover's, 0/0 means money game.
    """

    cube_value: int
    cube_owner: str          # bgsage owner string, mover-relative
    mover: int               # gnubg player index (0/1) on roll
    crawford: bool
    jacoby: bool             # money-game Jacoby rule in use
    match_length: int        # 0 = money game
    mover_score: int
    opponent_score: int
    die1: int                # 0 when not rolled yet
    die2: int
    doubled: bool            # a double is pending (take/drop decision)
    game_state: int
    resigned: int
    turn: int

    @property
    def is_money(self) -> bool:
        return self.match_length == 0

    @property
    def away1(self) -> int:
        return 0 if self.is_money else self.match_length - self.mover_score

    @property
    def away2(self) -> int:
        return 0 if self.is_money else self.match_length - self.opponent_score


def decode_match_id(match_id: str) -> MatchContext:
    """Decode a 12-char GnuBG Match ID (matchid.c bit layout)."""
    key = _decode_id(match_id, MATCH_ID_LENGTH, MATCH_KEY_BYTES, "Match id")

    cube_value = 1 << _get_bits(key, 0, 4)
    owner_raw = _get_bits(key, 4, 2)
    cube_owner_player = owner_raw if owner_raw in (0, 1) else _CUBE_OWNER_CENTERED
    mover = _get_bits(key, 6, 1)
    crawford = bool(_get_bits(key, 7, 1))
    game_state = _get_bits(key, 8, 3)
    turn = _get_bits(key, 11, 1)
    doubled = bool(_get_bits(key, 12, 1))
    resigned = _get_bits(key, 13, 2)
    die1 = _get_bits(key, 15, 3)
    die2 = _get_bits(key, 18, 3)
    match_length = _get_bits(key, 21, 15)
    score0 = _get_bits(key, 36, 15)
    score1 = _get_bits(key, 51, 15)
    # Bit 66 stores the INVERSE: set means Jacoby is NOT in use.
    jacoby = not bool(_get_bits(key, 66, 1))

    if cube_owner_player == _CUBE_OWNER_CENTERED:
        cube_owner = CUBE_OWNER_CENTERED
    elif cube_owner_player == mover:
        cube_owner = CUBE_OWNER_PLAYER
    else:
        cube_owner = CUBE_OWNER_OPPONENT

    mover_score = score0 if mover == 0 else score1
    opponent_score = score1 if mover == 0 else score0

    return MatchContext(
        cube_value=cube_value,
        cube_owner=cube_owner,
        mover=mover,
        crawford=crawford,
        jacoby=jacoby,
        match_length=match_length,
        mover_score=mover_score,
        opponent_score=opponent_score,
        die1=die1,
        die2=die2,
        doubled=doubled,
        game_state=game_state,
        resigned=resigned,
        turn=turn,
    )


def encode_match_id(context: MatchContext) -> str:
    """Encode a MatchContext back to a 12-char Match ID (test inverse)."""
    key = bytearray(MATCH_KEY_BYTES)

    log_cube = 0
    cube = context.cube_value
    while cube > 1:
        cube >>= 1
        log_cube += 1
    _set_bits(key, 0, 4, log_cube)

    if context.cube_owner == CUBE_OWNER_CENTERED:
        owner_raw = 3
    elif context.cube_owner == CUBE_OWNER_PLAYER:
        owner_raw = context.mover
    else:
        owner_raw = 1 - context.mover
    _set_bits(key, 4, 2, owner_raw)

    _set_bits(key, 6, 1, context.mover)
    _set_bits(key, 7, 1, int(context.crawford))
    _set_bits(key, 8, 3, context.game_state)
    _set_bits(key, 11, 1, context.turn)
    _set_bits(key, 12, 1, int(context.doubled))
    _set_bits(key, 13, 2, context.resigned)
    die_hi, die_lo = ((context.die1, context.die2)
                      if context.die1 >= context.die2
                      else (context.die2, context.die1))
    _set_bits(key, 15, 3, die_hi)
    _set_bits(key, 18, 3, die_lo)
    _set_bits(key, 21, 15, context.match_length)
    score0 = context.mover_score if context.mover == 0 else context.opponent_score
    score1 = context.opponent_score if context.mover == 0 else context.mover_score
    _set_bits(key, 36, 15, score0)
    _set_bits(key, 51, 15, score1)
    _set_bits(key, 66, 1, int(not context.jacoby))

    return base64.b64encode(bytes(key)).decode("ascii").rstrip("=")
