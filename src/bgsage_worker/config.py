# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Customation AS
"""Worker configuration, loaded from the environment (12-factor).

The engine catalog (`BGSAGE_ENGINES`) is the worker-side mirror of the
caller's `evaluation_engine` rows for the engines routed to this queue.
Both are deployment artifacts wired by the same operator; a command whose
EngineId is missing here fails loudly with an error event rather than
being guessed at.

Example:

    BGSAGE_ENGINES={
      "30": {"kind": "ply",   "plies": 1},
      "31": {"kind": "ply",   "plies": 2},
      "32": {"kind": "ply",   "plies": 3},
      "33": {"kind": "fixed", "level": "truncated3", "timeoutSeconds": 300},
      "34": {"kind": "fixed", "level": "rollout", "timeoutSeconds": 3600,
             "analyzer": {"n_trials": 1296, "truncation_depth": 0,
                           "ultra_late_threshold": 9999,
                           "checker": {"ply": 3}, "cube": {"ply": 3}}}
    }

Ply values are XG-convention (1-ply = raw NN), matching bgsage.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional

ENGINE_KIND_PLY = "ply"
ENGINE_KIND_FIXED = "fixed"

_PLY_LEVELS = {1: "1ply", 2: "2ply", 3: "3ply", 4: "4ply"}

# Cooperative cancellation exists only at rollout/truncated levels; plain
# ply evaluations run to completion once started.
_CANCELLABLE_LEVELS = {"truncated1", "truncated2", "truncated3", "rollout"}

DEFAULT_PLY_TIMEOUT_SECONDS = 8.0
DEFAULT_FIXED_TIMEOUT_SECONDS = 600.0

# Env var names — defined once, used by load and by error messages.
ENV_COMMANDS_QUEUE_URL = "BGSAGE_COMMANDS_QUEUE_URL"
ENV_EVENTS_TOPIC_ARN = "BGSAGE_EVENTS_TOPIC_ARN"
ENV_SQS_ENDPOINT = "BGSAGE_SQS_ENDPOINT"
ENV_SNS_ENDPOINT = "BGSAGE_SNS_ENDPOINT"
ENV_REGION = "BGSAGE_AWS_REGION"
ENV_SQS_ACCESS_KEY = "BGSAGE_SQS_ACCESS_KEY"
ENV_SQS_SECRET_KEY = "BGSAGE_SQS_SECRET_KEY"
ENV_SNS_ACCESS_KEY = "BGSAGE_SNS_ACCESS_KEY"
ENV_SNS_SECRET_KEY = "BGSAGE_SNS_SECRET_KEY"
ENV_ENGINES = "BGSAGE_ENGINES"
ENV_MAX_PARALLEL = "BGSAGE_MAX_PARALLEL_EVALUATIONS"
ENV_PARALLEL_THREADS = "BGSAGE_PARALLEL_THREADS"
ENV_METRICS_PORT = "BGSAGE_METRICS_PORT"
ENV_VISIBILITY_TIMEOUT = "BGSAGE_VISIBILITY_TIMEOUT_SECONDS"
ENV_VISIBILITY_HEARTBEAT = "BGSAGE_VISIBILITY_HEARTBEAT_SECONDS"
ENV_WAIT_TIME = "BGSAGE_WAIT_TIME_SECONDS"
ENV_MAX_MESSAGES = "BGSAGE_MAX_MESSAGES"

DEFAULT_REGION = "fr-par"
DEFAULT_METRICS_PORT = 9109
DEFAULT_VISIBILITY_TIMEOUT_SECONDS = 60
DEFAULT_VISIBILITY_HEARTBEAT_SECONDS = 20
DEFAULT_WAIT_TIME_SECONDS = 20
DEFAULT_MAX_MESSAGES = 10
DEFAULT_MAX_PARALLEL = 1
DEFAULT_PARALLEL_THREADS = 0  # 0 = bgsage auto (max(2, cpu count))


class ConfigError(Exception):
    """Raised at startup for missing or malformed configuration."""


def _analyzer_kwargs_from_json(raw: Mapping[str, Any]) -> dict[str, Any]:
    """Translate the JSON analyzer block into BgBotAnalyzer kwargs.

    Nested {"ply": n} / {"rollout_trials": ...} dicts become
    bgbot_cpp.TrialEvalConfig instances (checker/cube and their _late
    variants); everything else passes through as-is.
    """
    import bgbot_cpp  # deferred so config parsing is importable without the engine

    trial_config_fields = {"checker", "checker_late", "cube", "cube_late"}
    kwargs: dict[str, Any] = {}
    for key, value in raw.items():
        if key in trial_config_fields:
            if not isinstance(value, Mapping):
                raise ConfigError(f"Analyzer option {key!r} must be an object, got {value!r}")
            kwargs[key] = bgbot_cpp.TrialEvalConfig(**value)
        else:
            kwargs[key] = value
    return kwargs


@dataclass(frozen=True)
class EngineSpec:
    """One evaluation_engine row as this worker serves it."""

    engine_id: int
    kind: str
    plies: int
    fixed_level: Optional[str]
    timeout_seconds: float
    analyzer_kwargs: dict[str, Any] = field(default_factory=dict)

    @staticmethod
    def from_json(engine_id: int, raw: Mapping[str, Any]) -> "EngineSpec":
        kind = raw.get("kind")
        if kind not in (ENGINE_KIND_PLY, ENGINE_KIND_FIXED):
            raise ConfigError(
                f"Engine {engine_id}: kind must be '{ENGINE_KIND_PLY}' or "
                f"'{ENGINE_KIND_FIXED}', got {kind!r}")

        fixed_level = None
        if kind == ENGINE_KIND_FIXED:
            # Fixed-level engines (truncated rollouts, full rollouts) carry
            # no ply dimension on the wire: their engine row has a NULL
            # PlyDepth, commands arrive with Plies=0, and persisted rows
            # keep 0 — the engine id alone encodes the depth. A 'plies'
            # key here would claim a dimension the contract doesn't have.
            if "plies" in raw:
                raise ConfigError(
                    f"Engine {engine_id}: fixed engines take no 'plies' — "
                    "the level string is the whole depth story")
            plies = 0
            fixed_level = raw.get("level")
            if not isinstance(fixed_level, str) or not fixed_level:
                raise ConfigError(f"Engine {engine_id}: fixed engines require 'level'")
        else:
            plies = raw.get("plies")
            if not isinstance(plies, int) or plies not in _PLY_LEVELS:
                raise ConfigError(
                    f"Engine {engine_id}: ply depth must be one of {sorted(_PLY_LEVELS)}")

        timeout = raw.get("timeoutSeconds")
        if timeout is None:
            timeout = (DEFAULT_PLY_TIMEOUT_SECONDS if kind == ENGINE_KIND_PLY
                       else DEFAULT_FIXED_TIMEOUT_SECONDS)
        if not isinstance(timeout, (int, float)) or timeout <= 0:
            raise ConfigError(f"Engine {engine_id}: 'timeoutSeconds' must be positive")

        analyzer_raw = raw.get("analyzer") or {}
        if not isinstance(analyzer_raw, Mapping):
            raise ConfigError(f"Engine {engine_id}: 'analyzer' must be an object")

        return EngineSpec(
            engine_id=engine_id,
            kind=kind,
            plies=plies,
            fixed_level=fixed_level,
            timeout_seconds=float(timeout),
            analyzer_kwargs=_analyzer_kwargs_from_json(analyzer_raw),
        )

    def resolve_level(self, command_plies: int) -> tuple[str, int]:
        """(eval_level, plies to stamp on persisted rows).

        Plies 0 means "engine default", mirroring the .NET handler. For
        ply engines a non-zero command value is honored (the caller
        derived it from this row's PlyDepth; honoring it keeps the two
        sides' behavior identical). Fixed-level engines always run their
        configured level and stamp Plies=0 — the caller dedups persisted
        rows with `PlyDepth ?? 0`, so the stamp must be 0 for rows whose
        engine has no ply dimension or re-evaluation dedup never matches.
        """
        if self.kind == ENGINE_KIND_PLY:
            effective = command_plies if command_plies > 0 else self.plies
            level = _PLY_LEVELS.get(effective)
            if level is None:
                raise ConfigError(
                    f"Engine {self.engine_id}: unsupported ply depth {effective}")
            return level, effective
        return self.fixed_level or "", 0

    def reachable_levels(self) -> list[str]:
        """Levels to warm at startup: each spec's own configured level."""
        return [self.resolve_level(0)[0]]

    def supports_cancellation(self, level: str) -> bool:
        return level in _CANCELLABLE_LEVELS

    def analyzer_cache_key(self, level: str) -> str:
        # Engines sharing level + analyzer kwargs share one analyzer; the
        # kwargs dict is small and JSON-stable enough to key on its repr
        # of sorted items (TrialEvalConfig reprs are stable per config).
        details = tuple(sorted((k, repr(v)) for k, v in self.analyzer_kwargs.items()))
        return f"{level}|{details}"


@dataclass(frozen=True)
class EngineCatalog:
    engines: dict[int, EngineSpec]

    @staticmethod
    def from_json(text: str) -> "EngineCatalog":
        try:
            raw = json.loads(text)
        except json.JSONDecodeError as ex:
            raise ConfigError(f"{ENV_ENGINES} is not valid JSON: {ex}") from ex
        if not isinstance(raw, dict) or not raw:
            raise ConfigError(f"{ENV_ENGINES} must be a non-empty JSON object")

        engines: dict[int, EngineSpec] = {}
        for key, value in raw.items():
            try:
                engine_id = int(key)
            except ValueError as ex:
                raise ConfigError(f"{ENV_ENGINES} key {key!r} is not an engine id") from ex
            engines[engine_id] = EngineSpec.from_json(engine_id, value)
        return EngineCatalog(engines=engines)


@dataclass(frozen=True)
class WorkerConfig:
    commands_queue_url: str
    events_topic_arn: str
    sqs_endpoint: str
    sns_endpoint: str
    region: str
    sqs_access_key: Optional[str]
    sqs_secret_key: Optional[str]
    sns_access_key: Optional[str]
    sns_secret_key: Optional[str]
    engines: EngineCatalog
    max_parallel_evaluations: int
    parallel_threads: int
    metrics_port: int
    visibility_timeout_seconds: int
    visibility_heartbeat_seconds: int
    wait_time_seconds: int
    max_messages: int


def _require(env: Mapping[str, str], name: str) -> str:
    value = env.get(name)
    if not value:
        raise ConfigError(f"{name} is required")
    return value


def _int_option(env: Mapping[str, str], name: str, default: int, minimum: int = 1) -> int:
    raw = env.get(name)
    if raw is None or raw == "":
        return default
    try:
        value = int(raw)
    except ValueError as ex:
        raise ConfigError(f"{name} must be an integer, got {raw!r}") from ex
    if value < minimum:
        raise ConfigError(f"{name} must be >= {minimum}, got {value}")
    return value


def load_config(env: Optional[Mapping[str, str]] = None) -> WorkerConfig:
    env = env if env is not None else os.environ

    heartbeat = _int_option(env, ENV_VISIBILITY_HEARTBEAT, DEFAULT_VISIBILITY_HEARTBEAT_SECONDS)
    visibility = _int_option(env, ENV_VISIBILITY_TIMEOUT, DEFAULT_VISIBILITY_TIMEOUT_SECONDS)
    if heartbeat >= visibility:
        raise ConfigError(
            f"{ENV_VISIBILITY_HEARTBEAT} ({heartbeat}) must be shorter than "
            f"{ENV_VISIBILITY_TIMEOUT} ({visibility}) or messages will redeliver mid-eval")

    return WorkerConfig(
        commands_queue_url=_require(env, ENV_COMMANDS_QUEUE_URL),
        events_topic_arn=_require(env, ENV_EVENTS_TOPIC_ARN),
        sqs_endpoint=_require(env, ENV_SQS_ENDPOINT),
        sns_endpoint=_require(env, ENV_SNS_ENDPOINT),
        region=env.get(ENV_REGION) or DEFAULT_REGION,
        sqs_access_key=env.get(ENV_SQS_ACCESS_KEY),
        sqs_secret_key=env.get(ENV_SQS_SECRET_KEY),
        sns_access_key=env.get(ENV_SNS_ACCESS_KEY),
        sns_secret_key=env.get(ENV_SNS_SECRET_KEY),
        engines=EngineCatalog.from_json(_require(env, ENV_ENGINES)),
        max_parallel_evaluations=_int_option(env, ENV_MAX_PARALLEL, DEFAULT_MAX_PARALLEL),
        parallel_threads=_int_option(env, ENV_PARALLEL_THREADS, DEFAULT_PARALLEL_THREADS, minimum=0),
        metrics_port=_int_option(env, ENV_METRICS_PORT, DEFAULT_METRICS_PORT),
        visibility_timeout_seconds=visibility,
        visibility_heartbeat_seconds=heartbeat,
        wait_time_seconds=_int_option(env, ENV_WAIT_TIME, DEFAULT_WAIT_TIME_SECONDS, minimum=0),
        max_messages=_int_option(env, ENV_MAX_MESSAGES, DEFAULT_MAX_MESSAGES),
    )
