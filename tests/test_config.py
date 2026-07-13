# SPDX-License-Identifier: AGPL-3.0-or-later
# Copyright (C) 2026 Customation AS
import pytest

from bgsage_worker.config import (
    ConfigError,
    EngineCatalog,
    ENV_COMMANDS_QUEUE_URL,
    ENV_ENGINES,
    ENV_EVENTS_TOPIC_ARN,
    ENV_SNS_ENDPOINT,
    ENV_SQS_ENDPOINT,
    ENV_VISIBILITY_HEARTBEAT,
    ENV_VISIBILITY_TIMEOUT,
    load_config,
)

VALID_ENGINES = (
    '{"30": {"kind": "ply", "plies": 2},'
    ' "33": {"kind": "fixed", "level": "truncated3", "timeoutSeconds": 300}}'
)


def _valid_env(**overrides):
    env = {
        ENV_COMMANDS_QUEUE_URL: "http://localhost:4566/000000000000/eval-commands-bgsage",
        ENV_EVENTS_TOPIC_ARN: "arn:aws:sns:us-east-1:000000000000:customation-events",
        ENV_SQS_ENDPOINT: "http://localhost:4566",
        ENV_SNS_ENDPOINT: "http://localhost:4566",
        ENV_ENGINES: VALID_ENGINES,
    }
    env.update(overrides)
    return env


class TestEngineCatalog:
    def test_ply_and_fixed_engines_parse(self):
        catalog = EngineCatalog.from_json(VALID_ENGINES)
        assert set(catalog.engines) == {30, 33}
        assert catalog.engines[30].resolve_level(0) == ("2ply", 2)
        assert catalog.engines[33].resolve_level(0) == ("truncated3", 0)

    def test_command_plies_honored_for_ply_engines(self):
        catalog = EngineCatalog.from_json(VALID_ENGINES)
        assert catalog.engines[30].resolve_level(3) == ("3ply", 3)

    def test_fixed_engines_always_stamp_zero_plies(self):
        # The caller dedups persisted rows with PlyDepth ?? 0; fixed rows
        # have NULL PlyDepth so the stamp must be 0, whatever the worker's
        # internal decision depth is.
        catalog = EngineCatalog.from_json(VALID_ENGINES)
        assert catalog.engines[33].resolve_level(0)[1] == 0

    def test_fixed_engine_rejects_plies_key(self):
        with pytest.raises(ConfigError):
            EngineCatalog.from_json(
                '{"33": {"kind": "fixed", "level": "truncated3", "plies": 3}}')

    def test_ply_engine_requires_known_depth(self):
        with pytest.raises(ConfigError):
            EngineCatalog.from_json('{"30": {"kind": "ply", "plies": 7}}')

    def test_unknown_kind_rejected(self):
        with pytest.raises(ConfigError):
            EngineCatalog.from_json('{"30": {"kind": "magic", "plies": 2}}')

    def test_empty_catalog_rejected(self):
        with pytest.raises(ConfigError):
            EngineCatalog.from_json("{}")


class TestLoadConfig:
    def test_valid_environment_loads(self):
        config = load_config(_valid_env())
        assert config.max_parallel_evaluations == 1
        assert 30 in config.engines.engines

    def test_missing_queue_url_fails(self):
        env = _valid_env()
        del env[ENV_COMMANDS_QUEUE_URL]
        with pytest.raises(ConfigError):
            load_config(env)

    def test_heartbeat_must_beat_visibility_timeout(self):
        with pytest.raises(ConfigError):
            load_config(_valid_env(**{
                ENV_VISIBILITY_TIMEOUT: "30",
                ENV_VISIBILITY_HEARTBEAT: "30",
            }))
