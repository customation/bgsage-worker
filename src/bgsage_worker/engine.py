# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Customation AS
"""bgsage evaluation mapped onto the GammonBase result contracts.

Semantic conventions mirrored from the gnubg-backed evaluator so results
from both engine families are interchangeable rows downstream:

  * All probabilities are [0,1]; NaN collapses to 0 with a warning and
    infinities clamp, at the source.
  * PositionEvaluated: Equity is CUBELESS in [-1,1]; CubefulEquity is in
    [-3,3]; probabilities are the ON-ROLL player's, pre-roll.
  * CubeEvaluated: equities are the offerer's, normalized to money-equity
    space (Double/Pass = +1.0); the persisted action collapses to
    NoDouble/Double plus the TooGoodToDouble flag.
  * MoveHint: sorted best-first, Rank is 1-based, ErrorVsBest is
    best - this, dice canonicalized die1 <= die2, equity clamped [-1,1].

Ply convention: bgsage counts plies the XG way (1-ply = raw NN). The
`Plies` value on bgsage engine rows and commands is XG-convention and maps
directly to eval_level "{n}ply". gnubg engine rows count gnubg-style
(0-ply = raw NN); the two families' Plies values are NOT comparable.
"""

from __future__ import annotations

import logging
import math
import re
import threading
from datetime import datetime, timezone
from typing import Optional

from bgsage import BgBotAnalyzer, RolloutCancelled
from bgsage.board import can_double_match, flip_board
from bgsage.text_export import compute_move_notation

from .config import EngineCatalog, EngineSpec, ENGINE_KIND_PLY
from .contracts import (
    AnalyzeMove,
    CubeAction,
    CubeEvaluated,
    EvaluateCube,
    EvaluateMoves,
    EvaluatePosition,
    MoveAnalyzed,
    MoveHint,
    MovesEvaluated,
    PositionEvaluated,
    caused_by,
)
from .gnubg_ids import (
    CUBE_OWNER_CENTERED,
    CUBE_OWNER_OPPONENT,
    CUBE_OWNER_PLAYER,
    GnubgIdError,
    MatchContext,
    decode_match_id,
    decode_position_id,
)

log = logging.getLogger(__name__)

# Clamp bounds — identical to GnuBgApiEvaluator's. Downstream storage uses
# decimal columns and JSON, neither of which representes NaN/Inf.
EQUITY_MIN, EQUITY_MAX = -1.0, 1.0
CUBEFUL_MIN, CUBEFUL_MAX = -3.0, 3.0
PROB_MIN, PROB_MAX = 0.0, 1.0

# Schema cap on match_gnu_id (VARCHAR(12)); mirrored from the .NET evaluator.
MATCH_ID_MAX_LENGTH = 12

# bgsage board indices: 25 = mover's bar, 0 = opponent's bar (hit checkers
# land there). Bearing off removes a checker without a destination index.
MOVER_BAR = 25
OPPONENT_BAR = 0

BAR_TOKEN = "bar"
OFF_TOKEN = "off"

_FLIP_OWNER = {
    CUBE_OWNER_CENTERED: CUBE_OWNER_CENTERED,
    CUBE_OWNER_PLAYER: CUBE_OWNER_OPPONENT,
    CUBE_OWNER_OPPONENT: CUBE_OWNER_PLAYER,
}

# One notation token: a source, one or more hop targets (gnubg chains
# multi-hop moves: "24/22*/16"), optional hit stars, optional "(n)" repeat.
_NOTATION_TOKEN = re.compile(
    rf"^(?P<chain>(?:{BAR_TOKEN}|\d+)(?:/(?:{OFF_TOKEN}|\d+)\*?)+)(?:\((?P<count>\d+)\))?$",
    re.IGNORECASE,
)


def _parse_notation_token(token: str) -> tuple[list[tuple[str, str]], int]:
    """One token -> ([(from, to), ...] hop pairs, repeat count).

    Hit stars are identity-irrelevant here (the hit is implied by the
    board) and are stripped. Segments are lowercase "bar", "off" or a
    point number as text.
    """
    match = _NOTATION_TOKEN.match(token)
    if match is None:
        raise ValueError(f"Unparseable move token {token!r}")
    segments = [s.rstrip("*").lower() for s in match.group("chain").split("/")]
    hops = list(zip(segments, segments[1:]))
    return hops, int(match.group("count") or 1)


class EvaluationTimeout(Exception):
    """Raised when an evaluation exceeded its engine's time budget."""


class EngineConfigError(Exception):
    """Raised when a command references an engine this worker doesn't serve."""


def _sanitize(value: float, lo: float, hi: float, field: str, position_id: str) -> float:
    if math.isnan(value):
        log.warning("bgsage returned NaN for %s on position %s — clamping to 0", field, position_id)
        return 0.0
    if math.isinf(value):
        bound = hi if value > 0 else lo
        log.warning("bgsage returned %s for %s on position %s — clamping to %s",
                    value, field, position_id, bound)
        return bound
    return min(hi, max(lo, value))


def _truncate_match_id(gnubg_match_id: str) -> str:
    return (gnubg_match_id or "")[:MATCH_ID_MAX_LENGTH]


def normalize_notation(notation: str) -> str:
    """Rewrite bgsage's notation into the gnubg-evaluator shape.

    The gnubg-backed rows carry one part per hop, no hit stars and no
    grouping ("13/8 6/1"). bgsage's compute_move_notation stars hits and
    groups repeats ("bar/20*", "6/off(2)") — expand the groups and drop
    the stars so both engine families' MoveNotation reads identically.
    """
    parts: list[str] = []
    for token in notation.split():
        try:
            hops, count = _parse_notation_token(token)
        except ValueError:
            # Unknown token shapes pass through untouched — better an odd
            # notation string than a dropped move.
            log.warning("Unrecognized move notation token %r in %r", token, notation)
            parts.append(token)
            continue
        for _ in range(count):
            parts.extend(f"{source}/{target}" for source, target in hops)
    return " ".join(parts)


def apply_move_notation(board: list[int], notation: str) -> list[int]:
    """Apply a move in gnubg notation to a mover-perspective board.

    Used to identify the played move by its resulting position instead of
    by string comparison — notation styles differ across sources (merged
    hops, hit markers, grouping) but the resulting board does not.
    """
    result = list(board)
    for token in notation.split():
        hops, count = _parse_notation_token(token)
        for _ in range(count):
            for source_text, target_text in hops:
                if source_text == BAR_TOKEN:
                    if result[MOVER_BAR] <= 0:
                        raise ValueError(f"Move {notation!r} enters from an empty bar")
                    result[MOVER_BAR] -= 1
                else:
                    source = int(source_text)
                    if not 1 <= source <= 24 or result[source] <= 0:
                        raise ValueError(f"Move {notation!r} lifts from empty point {source}")
                    result[source] -= 1

                if target_text == OFF_TOKEN:
                    continue
                target = int(target_text)
                if not 1 <= target <= 24:
                    raise ValueError(f"Move {notation!r} lands outside the board")
                if result[target] < -1:
                    raise ValueError(f"Move {notation!r} lands on a made opposing point")
                if result[target] == -1:  # hit: the blot goes to the opponent's bar
                    result[target] = 0
                    result[OPPONENT_BAR] += 1
                result[target] += 1
    return result


def _invert_probs_fields(probs) -> dict[str, float]:
    """Mover-perspective post-move probs -> on-roll player's perspective."""
    return {
        "win": 1.0 - probs.win,
        "gammon_win": probs.gammon_loss,
        "backgammon_win": probs.backgammon_loss,
        "gammon_loss": probs.gammon_win,
        "backgammon_loss": probs.backgammon_win,
    }


class _Deadline:
    def __init__(self, seconds: float):
        self._event = threading.Event()
        self._timer = threading.Timer(seconds, self._event.set)
        self._timer.daemon = True

    def __enter__(self):
        self._timer.start()
        return self

    def __exit__(self, *exc):
        self._timer.cancel()

    @property
    def expired(self) -> bool:
        return self._event.is_set()

    def watch(self, analyzer: BgBotAnalyzer) -> threading.Timer:
        """Arm a timer that cancels a running rollout at the deadline."""
        remaining = max(0.0, self._timer.interval)
        timer = threading.Timer(remaining, analyzer.cancel)
        timer.daemon = True
        timer.start()
        return timer


class BgSageEngine:
    """One engine catalog's worth of reusable analyzers.

    Analyzer construction loads every weight file from disk, so instances
    are built once per (engine spec, effective level) and reused. Calls
    into one analyzer are serialized with a per-analyzer lock: the
    analyzer parallelizes a single evaluation across cores internally, and
    rollout cancel/seed state is per-instance.
    """

    def __init__(self, catalog: EngineCatalog, parallel_threads: int):
        self._catalog = catalog
        self._parallel_threads = parallel_threads
        self._analyzers: dict[str, tuple[BgBotAnalyzer, threading.Lock]] = {}
        self._analyzers_lock = threading.Lock()

    def warm_up(self) -> None:
        """Construct every analyzer the catalog can reach — fail fast at
        startup instead of on the first live command."""
        for engine_id, spec in self._catalog.engines.items():
            for level in spec.reachable_levels():
                self._analyzer(spec, level)
                log.info("Analyzer ready: engine %s level %s", engine_id, level)

    def _analyzer(self, spec: EngineSpec, level: str) -> tuple[BgBotAnalyzer, threading.Lock]:
        key = spec.analyzer_cache_key(level)
        with self._analyzers_lock:
            entry = self._analyzers.get(key)
            if entry is None:
                kwargs = dict(spec.analyzer_kwargs)
                kwargs.setdefault("parallel_threads", self._parallel_threads)
                log.info("Constructing BgBotAnalyzer(eval_level=%s, %s)", level, kwargs)
                entry = (BgBotAnalyzer(eval_level=level, cubeful=True, **kwargs), threading.Lock())
                self._analyzers[key] = entry
        return entry

    def _resolve(self, engine_id: int, plies: int) -> tuple[EngineSpec, str, int]:
        spec = self._catalog.engines.get(engine_id)
        if spec is None:
            raise EngineConfigError(
                f"Engine {engine_id} is not configured on this worker "
                f"(configured: {sorted(self._catalog.engines)})")
        level, effective_plies = spec.resolve_level(plies)
        # The worker's Recv line carries the engine id the caller asked for;
        # this is what that id actually became. The two are the pair that can
        # silently diverge — a command's Plies=0 means "engine default", and
        # BGSAGE_ENGINES is a deployment artifact that can disagree with the
        # evaluation_engine rows it mirrors. Without this, a wrong-parity cube
        # (engine 30 is bgsage at 2 plies, XG counting) is invisible in prod.
        log.info("Level engine=%s requested_plies=%s -> level=%s stamped_plies=%s",
                 engine_id, plies, level, effective_plies)
        return spec, level, effective_plies

    # ------------------------------------------------------------------
    # Shared decode helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _decode(position_id: str, match_id: str) -> tuple[list[int], MatchContext]:
        board = decode_position_id(position_id)
        context = decode_match_id(match_id)
        return board, context

    @staticmethod
    def _cube_kwargs(context: MatchContext) -> dict:
        # bgsage force-disables jacoby/beaver in match play itself; passing
        # them unconditionally keeps the call sites uniform.
        return {
            "cube_value": context.cube_value,
            "cube_owner": context.cube_owner,
            "away1": context.away1,
            "away2": context.away2,
            "is_crawford": context.crawford,
            "jacoby": context.jacoby,
        }

    # ------------------------------------------------------------------
    # EvaluatePosition
    # ------------------------------------------------------------------

    def evaluate_position(self, command: EvaluatePosition) -> PositionEvaluated:
        spec, level, effective = self._resolve(command.engine_id, command.plies)
        board, context = self._decode(command.gnubg_position_id, command.gnubg_match_id)
        analyzer, lock = self._analyzer(spec, level)

        # The command's position is a pre-roll node for the mover: the
        # opponent "just moved" into it. bgsage's static evaluation is
        # post-move from the just-moved player's perspective, so flip the
        # board (and the cube/match context with it), evaluate, and invert
        # the result back to the mover. Probability inversion is exact;
        # equity negation is exact for money and for gnubg-style
        # normalized match equities (the mwc->equity map is antisymmetric
        # under swapping the players).
        flipped = flip_board(board)
        kwargs = self._cube_kwargs(context)
        analysis = self._run(
            analyzer, lock, spec, level,
            lambda: analyzer.post_move_analytics(
                flipped,
                cube_owner=_FLIP_OWNER[kwargs["cube_owner"]],
                cube_value=kwargs["cube_value"],
                away1=kwargs["away2"],
                away2=kwargs["away1"],
                is_crawford=kwargs["is_crawford"],
                jacoby=kwargs["jacoby"],
            ))

        pid = command.gnubg_position_id
        probs = _invert_probs_fields(analysis.probs)
        cubeless = -analysis.cubeless_equity
        cubeful = -analysis.cubeful_equity
        return caused_by(
            PositionEvaluated, command,
            Success=True,
            Equity=_sanitize(cubeless, EQUITY_MIN, EQUITY_MAX, "Equity", pid),
            CubefulEquity=_sanitize(cubeful, CUBEFUL_MIN, CUBEFUL_MAX, "CubefulEquity", pid),
            WinProb=_sanitize(probs["win"], PROB_MIN, PROB_MAX, "WinProb", pid),
            WinGammon=_sanitize(probs["gammon_win"], PROB_MIN, PROB_MAX, "WinGammon", pid),
            WinBackgammon=_sanitize(probs["backgammon_win"], PROB_MIN, PROB_MAX, "WinBackgammon", pid),
            LoseGammon=_sanitize(probs["gammon_loss"], PROB_MIN, PROB_MAX, "LoseGammon", pid),
            LoseBackgammon=_sanitize(probs["backgammon_loss"], PROB_MIN, PROB_MAX, "LoseBackgammon", pid),
        )

    # ------------------------------------------------------------------
    # EvaluateCube
    # ------------------------------------------------------------------

    def evaluate_cube(self, command: EvaluateCube) -> CubeEvaluated:
        spec, level, effective = self._resolve(command.engine_id, command.plies)
        board, context = self._decode(command.gnubg_position_id, command.gnubg_match_id)
        analyzer, lock = self._analyzer(spec, level)

        kwargs = self._cube_kwargs(context)
        result = self._run(
            analyzer, lock, spec, level,
            lambda: analyzer.cube_action(board, **kwargs))

        pid = command.gnubg_position_id
        no_double = _sanitize(result.equity_nd, CUBEFUL_MIN, CUBEFUL_MAX, "NoDoubleEquity", pid)
        take = _sanitize(result.equity_dt, CUBEFUL_MIN, CUBEFUL_MAX, "TakeEquity", pid)
        drop = _sanitize(result.equity_dp, CUBEFUL_MIN, CUBEFUL_MAX, "DropEquity", pid)

        # Doubling legality mirrors gnubg's NotAvailable -> NoDouble: a
        # mover who cannot legally turn the cube never gets a Double row,
        # whatever the equities say. can_double_match is a MATCH-PLAY rule
        # (its away1 <= cube_value dead-cube test reads away1=0 money games
        # as dead cubes and vetoed every money Double); in money play the
        # only legality question is ownership.
        may_double = context.cube_owner != CUBE_OWNER_OPPONENT and (
            (context.away1 == 0 and context.away2 == 0)
            or can_double_match(
                context.away1, context.away2, context.cube_value,
                context.cube_owner, context.crawford))
        action = CubeAction.DOUBLE if (may_double and result.should_double) else CubeAction.NO_DOUBLE
        # Too good: the optimal action is to play on for the gammon —
        # doubling is wrong only because cashing (+1) is worth less than
        # the position. Opponent would pass, and no-double beats the cash.
        too_good = (
            may_double
            and not result.should_double
            and not result.should_take
            and no_double > drop
        )

        probs = result.probs
        return caused_by(
            CubeEvaluated, command,
            Success=True,
            RecommendedAction=action,
            NoDoubleEquity=no_double,
            TakeEquity=take,
            DropEquity=drop,
            DoubleTakeGain=take - no_double,
            DoubleDropGain=drop - no_double,
            TooGoodToDouble=too_good,
            # bgsage's Janowski x is internal; not exposed on CubeActionResult.
            CubeEfficiency=None,
            # The pre-roll cubeless distribution IS the no-double branch's
            # distribution. bgsage computes no separate double-take branch
            # distribution, so those stay null rather than repeating data.
            OurWinProb=_sanitize(probs.win, PROB_MIN, PROB_MAX, "OurWinProb", pid),
            OurGammonProb=_sanitize(probs.gammon_win, PROB_MIN, PROB_MAX, "OurGammonProb", pid),
            OurBackgammonProb=_sanitize(probs.backgammon_win, PROB_MIN, PROB_MAX, "OurBackgammonProb", pid),
            OppWinProb=None,
            OppGammonProb=None,
            OppBackgammonProb=None,
        )

    # ------------------------------------------------------------------
    # EvaluateMoves / AnalyzeMove
    # ------------------------------------------------------------------

    def evaluate_moves(self, command: EvaluateMoves) -> MovesEvaluated:
        hints, _, die1, die2 = self._move_hints(
            command.engine_id, command.plies,
            command.gnubg_position_id, command.gnubg_match_id,
            command.dice1, command.dice2)
        return caused_by(
            MovesEvaluated, command,
            Success=True,
            Die1=die1,
            Die2=die2,
            Alternatives=hints,
        )

    def analyze_move(self, command: AnalyzeMove) -> MoveAnalyzed:
        hints, hint_boards, _, _ = self._move_hints(
            command.engine_id, command.plies,
            command.gnubg_position_id, command.gnubg_match_id,
            command.dice1, command.dice2)
        if not hints:
            raise RuntimeError(
                f"AnalyzeMove: no ranked alternatives for position "
                f"{command.gnubg_position_id} dice {command.dice1}{command.dice2}")

        best = hints[0]
        played = self._find_played(command, hints, hint_boards)
        return caused_by(
            MoveAnalyzed, command,
            Success=True,
            Played=played or best,
            Best=best,
        )

    @staticmethod
    def _find_played(
        command: AnalyzeMove,
        hints: list[MoveHint],
        hint_boards: dict[int, list[int]],
    ) -> Optional[MoveHint]:
        """Identify the played move among the hints by resulting position.

        Board identity is the real identity of a move; strings differ
        across sources (merged hops, stars, grouping). Falls back to the
        normalized-string comparison the gnubg evaluator uses if the
        played notation can't be applied to the board.
        """
        board = decode_position_id(command.gnubg_position_id)
        try:
            played_board = apply_move_notation(board, command.move)
        except ValueError as ex:
            log.warning("Cannot apply played move %r to %s (%s); falling back to "
                        "string comparison", command.move, command.gnubg_position_id, ex)
            wanted = _comparable_notation(command.move)
            return next((h for h in hints if _comparable_notation(h.move_notation) == wanted), None)

        for hint in hints:
            candidate = hint_boards.get(hint.rank)
            if candidate is not None and candidate == played_board:
                return hint
        return None

    def _move_hints(
        self,
        engine_id: int,
        plies: int,
        position_id: str,
        match_id: str,
        die1: int,
        die2: int,
    ) -> tuple[list[MoveHint], dict[int, list[int]], int, int]:
        if not 1 <= die1 <= 6 or not 1 <= die2 <= 6:
            raise ValueError("Dice must be 1-6")

        spec, level, effective = self._resolve(engine_id, plies)
        board, context = self._decode(position_id, match_id)
        analyzer, lock = self._analyzer(spec, level)

        kwargs = self._cube_kwargs(context)
        result = self._run(
            analyzer, lock, spec, level,
            lambda: analyzer.checker_play(board, die1, die2, **kwargs))

        best_equity = (
            _sanitize(result.moves[0].equity, EQUITY_MIN, EQUITY_MAX, "MoveEquity[best]", position_id)
            if result.moves else 0.0)

        sorted_die1, sorted_die2 = (die1, die2) if die1 <= die2 else (die2, die1)
        position_bytes = base64_position_bytes(position_id)
        truncated_match_id = _truncate_match_id(match_id)
        now = datetime.now(timezone.utc)

        hints: list[MoveHint] = []
        hint_boards: dict[int, list[int]] = {}
        for index, move in enumerate(result.moves):
            equity = _sanitize(move.equity, EQUITY_MIN, EQUITY_MAX, "MoveEquity", position_id)
            rank = index + 1
            notation = normalize_notation(
                compute_move_notation(board, move.board, die1, die2))
            hint_boards[rank] = list(move.board)
            hints.append(MoveHint(
                GnubgPositionId=position_bytes,
                GnubgMatchId=truncated_match_id,
                Die1=sorted_die1,
                Die2=sorted_die2,
                EvaluationEngineId=0,  # stamped by nobody — persister trusts the event's EngineId
                Plies=effective,
                Rank=rank,
                MoveNotation=notation,
                Equity=equity,
                ErrorVsBest=best_equity - equity,
                WinProb=_sanitize(move.probs.win, PROB_MIN, PROB_MAX, "WinProb", position_id),
                WinGammon=_sanitize(move.probs.gammon_win, PROB_MIN, PROB_MAX, "WinGammon", position_id),
                WinBackgammon=_sanitize(move.probs.backgammon_win, PROB_MIN, PROB_MAX, "WinBackgammon", position_id),
                LoseGammon=_sanitize(move.probs.gammon_loss, PROB_MIN, PROB_MAX, "LoseGammon", position_id),
                LoseBackgammon=_sanitize(move.probs.backgammon_loss, PROB_MIN, PROB_MAX, "LoseBackgammon", position_id),
                EvaluatedUtc=now,
            ))

        return hints, hint_boards, sorted_die1, sorted_die2

    # ------------------------------------------------------------------
    # Execution with deadline
    # ------------------------------------------------------------------

    def _run(self, analyzer: BgBotAnalyzer, lock: threading.Lock, spec: EngineSpec, level: str, call):
        """Run one analyzer call under the engine's time budget.

        Ply analyzers cannot be interrupted mid-evaluation (there is no
        cancellation below rollout level), so the deadline gates entry and
        an overrunning ply eval still returns its (late) result. Rollout
        and truncated levels are cancelled cooperatively at the deadline
        via BgBotAnalyzer.cancel(), which raises RolloutCancelled inside
        the evaluation.
        """
        with _Deadline(spec.timeout_seconds) as deadline:
            with lock:
                if deadline.expired:
                    raise EvaluationTimeout(
                        f"Evaluation timed out waiting for analyzer (level {level})")
                cancel_timer = None
                if spec.supports_cancellation(level):
                    analyzer.reset_cancel()
                    cancel_timer = deadline.watch(analyzer)
                try:
                    return call()
                except RolloutCancelled as ex:
                    raise EvaluationTimeout(
                        f"Evaluation timed out after {spec.timeout_seconds}s (level {level})") from ex
                finally:
                    if cancel_timer is not None:
                        cancel_timer.cancel()
                        analyzer.reset_cancel()


def base64_position_bytes(position_id: str) -> str:
    """MoveHint.GnubgPositionId: the 10-byte storage form, base64 as JSON."""
    import base64 as b64

    from .gnubg_ids import position_id_storage_bytes

    return b64.b64encode(position_id_storage_bytes(position_id)).decode("ascii")


def _comparable_notation(notation: str) -> str:
    """The gnubg evaluator's notation comparison collapse (fallback path)."""
    return notation.replace(" ", "").replace("*", "").lower()
