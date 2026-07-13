# bgsage-worker

A backgammon evaluation worker that runs the [Open Sage
(bgsage)](https://github.com/markbgsage/bgsage) engine behind an
SQS-compatible command queue and publishes results to an SNS-compatible
topic. Built for the evaluation bus of
[GammonBase](https://gammonbase.com), a backgammon broadcasting and
match-analysis platform; usable against any AWS-SQS/SNS-compatible
provider (Scaleway Queues/Topics, LocalStack, AWS).

## What it does

The worker polls one commands queue for four message types and answers
each with a result event:

| Command (`MessageType` attribute)                  | Result event                                     |
|----------------------------------------------------|--------------------------------------------------|
| `GammonBase.Evaluation.Commands.EvaluatePosition`  | `GammonBase.Evaluation.Events.PositionEvaluated` |
| `GammonBase.Evaluation.Commands.EvaluateCube`      | `GammonBase.Evaluation.Events.CubeEvaluated`     |
| `GammonBase.Evaluation.Commands.EvaluateMoves`     | `GammonBase.Evaluation.Events.MovesEvaluated`    |
| `GammonBase.Evaluation.Commands.AnalyzeMove`       | `GammonBase.Evaluation.Events.MoveAnalyzed`      |

Positions arrive as 14-character GnuBG Position IDs and match context as
12-character GnuBG Match IDs; the worker decodes both at its edge
(`src/bgsage_worker/gnubg_ids.py`) and feeds bgsage's `BgBotAnalyzer`.
Result semantics mirror the GnuBG-backed evaluator so both engine
families produce interchangeable rows: cubeless equity in [-1,1], cubeful
in [-3,3], probabilities from the on-roll player's perspective, move
hints ranked best-first with `ErrorVsBest`, cube actions collapsed to
NoDouble/Double plus a too-good flag.

The wire format is documented in `src/bgsage_worker/envelope.py`; the
JSON fixtures under `tests/fixtures/` are the shared contract with the
consuming application.

## Message lifecycle

* decoded + evaluated → publish success event, delete message
* decoded + engine error → publish failure event (`Success=false`), delete
* decoded + over time budget → publish failure event (`Error="Timeout"`), delete
* undecodable (poison) → log, delete
* event publish failed → keep the message; it redelivers and coalesces

Long rollouts are protected by a visibility-timeout heartbeat, duplicate
concurrent questions coalesce onto one engine run, and analyzers are
constructed once at startup (weights load from the bgsage wheel; the
stage9 model and bearoff database ship inside it).

## Configuration

Everything is environment variables — see `src/bgsage_worker/config.py`
for the authoritative list and defaults. The essentials:

```
BGSAGE_COMMANDS_QUEUE_URL   = https://sqs.../eval-commands-bgsage
BGSAGE_EVENTS_TOPIC_ARN     = arn:scw:sns:...:evaluation-events
BGSAGE_SQS_ENDPOINT         = https://sqs.mnq.fr-par.scaleway.com
BGSAGE_SNS_ENDPOINT         = https://sns.mnq.fr-par.scaleway.com
BGSAGE_SQS_ACCESS_KEY / BGSAGE_SQS_SECRET_KEY
BGSAGE_SNS_ACCESS_KEY / BGSAGE_SNS_SECRET_KEY
BGSAGE_ENGINES              = {"30": {"kind": "ply", "plies": 3},
                               "31": {"kind": "fixed", "level": "truncated3",
                                      "timeoutSeconds": 300}}
```

`BGSAGE_ENGINES` maps the caller's engine ids onto bgsage evaluation
levels. Ply numbers use the XG convention (1-ply = raw NN), the same
convention bgsage uses. A command for an unconfigured engine id is
answered with a failure event, never guessed.

## Requirements

* Python >= 3.10 on x86-64 with AVX2 (the published bgsage wheels are
  built with AVX2; any current server CPU qualifies) or an Apple Silicon
  mac. Model weights and the bearoff database ship inside the bgsage
  wheel — nothing to download.
* Roughly 1 GiB of memory with analyzers for several evaluation levels
  warm; size container requests accordingly.

## Run

```bash
pip install .
bgsage-worker
```

or

```bash
docker build -t bgsage-worker .
docker run --env-file worker.env bgsage-worker
```

`/health` and `/metrics` (Prometheus) are served on
`BGSAGE_METRICS_PORT` (default 9109).

## Tests

```bash
pip install .[dev]
pytest
```

The engine tests run the real bgsage engine at 1-ply (a few seconds).
Contract fixture tests validate the wire shapes against the JSON
documents in `tests/fixtures/`.

## License and provenance

**AGPL-3.0-or-later.** The engine this worker embeds,
[Open Sage (bgsage)](https://github.com/markbgsage/bgsage) by Mark
Higgins, is AGPL-3.0-or-later. The GnuBG Position ID and Match ID codecs
in `src/bgsage_worker/gnubg_ids.py` are ports of `positionid.c` and
`matchid.c` from [GNU Backgammon](https://www.gnu.org/software/gnubg/)
(GPL-3.0-or-later, © Gary Wong, Joern Thyssen and the gnubg AUTHORS);
GPLv3 code combines with AGPLv3 under section 13 of both licenses, and
the combined work is distributed under the AGPL.
