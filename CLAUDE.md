# CLAUDE.md

Quick reference for Claude Code agents in `cognitive-companion/`. The full reference is [AGENTS.md](AGENTS.md).

## Start here

1. Read [docs/README.md](docs/README.md) for the three-tier documentation delineation standard (`CLAUDE.md` + `.claude/skills/` vs. `docs/` vs. `../silvermind-project.github.io/docs/`).
2. Read [docs/systems-architecture.md](docs/systems-architecture.md) for the current system shape.
3. Read [docs/api/reference.md](docs/api/reference.md) before changing BFF contracts.
4. Use `backend/bootstrap/` as the source of truth for service wiring (see `backend/bootstrap/README.md` for the phase-by-phase attribute inventory); `backend/main.py` only builds the FastAPI app and includes routers.
5. Use `backend/steps/base.py`, `backend/models/pipeline.py`, and `backend/schemas/workflow.py` for pipeline and execution contracts.

## Skills to load

| Skill | Use when |
| --- | --- |
| `.claude/skills/engineering-standards/SKILL.md` | Backend/full-stack architecture, database code, tests, CTS signal consumers, logging, naming, and shared contracts |
| `.claude/skills/front-end/SKILL.md` | Vue, Vuetify, router, Tracking panels, composables, layout, drawers, dialogs, CSS, and frontend tests |
| `.claude/skills/data-visualization/SKILL.md` | Shared charts, mobility trends, monitoring, execution graphs, spatial overlays, provenance, and data-heavy UI |
| `.claude/skills/bff-api-design/SKILL.md` | Browser-visible envelopes/endpoints, MCP adapters, parity tests, authorization mappings, and import boundaries |
| `.claude/skills/daily-living/SKILL.md` | Daily-living detection, the activity ledger, hygiene/intent signals, semantic-memory writes, rule bundles, and inference load governance |
| `.claude/skills/cts-identity-admin/SKILL.md` | CTS keyframe identity displays, Person Hypothesis correction workflows, ReID review surfaces, visitor and identity provenance APIs |
| `.claude/skills/guided-companion/SKILL.md` | Guided routines, the guided-task state machine, interactive sessions, completion evaluators, the safety watch, escalation, and guided-task MCP tools |
| `.claude/skills/knowledge-and-cognitive-care/SKILL.md` | Knowledge Repository, Info Cards, Quizzes, Senior RAG Q&A, knowledge pipeline steps (`info_card`, `quiz_start`, `knowledge_query`), and senior-facing dementia-care UX |
| `/home/sriram/code/nanai/.claude/skills/nanai-workspace/SKILL.md` | Any change spanning more than one repository: repo map, gates, proto two-repo rule, milestone workflow |

Each `SKILL.md` lists its rules as one-liners; `engineering-standards` and `front-end` keep the
detail in `reference/` beside it and say which file to read when. Cross-cutting rules (markdown,
comments, time, the Python environment, migrations) are in `.claude/rules/` and load for matching
files.

## Current stack

- Backend: Python 3.14, FastAPI, SQLAlchemy 2.0, Pydantic 2.
- Frontend: Vue 3, Vuetify 3, Vite. Node.js 24.16.x is required.
- Database: PostgreSQL 18 with Alembic migrations.
- Storage: MinIO.
- Local AI: person ID, scene analysis, semantic memory, TTS, vLLM, llama.cpp, Gemini Live, Triton.

## Non-negotiable invariants

- `backend.core` has no upward imports.
- Services are wired in `backend/bootstrap/` phase modules (orchestrated by `backend/bootstrap/lifespan.py`) and read from `app.state`. `backend.bootstrap` may not be imported outside `backend.main` and itself, and may not import `backend.routers` (import-linter enforced).
- Routers are thin and permission-protected.
- New endpoints need `config/auth.yaml` coverage, a `response_model` (unless 204), and a
  `(path, method)` no other route already registers.
- Backend contract changes require `make contracts` plus `npm run generate:api`; both artifacts
  are committed and CI diff-gates them.
- Browser-visible BFF data should use one service function and MCP parity when applicable.
- Schema changes go through Alembic.
- Datetimes are timezone-aware UTC in storage.
- Markdown files avoid em dashes.
- Do not use system Python. Use `backend/.venv` or `uv run --project backend`.
- Never commit machine IP addresses, MAC addresses, PC names/hostnames, SSH host aliases, build account names, or local Windows paths into git (use RFC 5737 `192.0.2.x` and placeholders in docs/tests; keep real values in gitignored `scripts/ccwin.local.env`).

## Pipeline contract

Pipelines are directed graphs. Do not treat them as ordered step lists.
Shared camera aggregation primitives live in `backend/services/aggregation/`;
`media_window_poll` is the canonical reCamera and CTS polling step.

- `PipelineStep` stores step type, label, config, enabled flag, order tiebreaker, and canvas position.
- `PipelineEdge` connects `source_step_id/source_port` to `target_step_id/target_port`.
- `StepMetadata.output_ports` declares authoring ports.
- `StepResult.output_ports` declares runtime activated ports.
- `condition` emits `true` or `false`; most steps emit `main`.
- `StepResult` fields are `success`, `data`, `should_continue`, `output_ports`, and `wait_until`.
- Do not reintroduce `next_step_id`.
- An output port may fan out to multiple targets, and a step may fan in (join). The executor traverses in-degree-gated: a join runs once, after all parents; dead branches (a `condition`'s unactivated port) are skipped and the skip propagates. `build_adjacency` maps `{source: {port: [targets]}}`.
- The single-entry-node rule is execution-time only. Edge-save (`PUT /rules/{id}/edges`) uses `validate_graph(check_entry=False)` so in-progress pipelines with unwired steps stay editable; structural checks (cycles, ports, unknown steps) always run.
- `wait`/`interactive_prompt` must be on a linear segment; in a parallel branch the executor fails loud (resume cannot rebuild sibling branches).
- **Callable Rules (Vision Gates):** Rules with `trigger_types == []` are callable rules representing vision-gate validation graphs. They are excluded from scheduling, telegram, webhooks, and rules listings by default.
- **Gate-Safe & Gate-Only Steps:** Steps with `gate_safe=True` (read-only perception/logic steps, e.g. `media_window_poll`, `scene_analysis`, `condition`, `gate_verdict`, etc.) are allowed to run inside non-durable gate graphs. Steps with `gate_only=True` (such as `gate_verdict`) only appear in vision-gate graph palettes.

Current built-in step types: `activity_detection`, `activity_session_start`, `activity_session_end`, `condition`, `daily_report`, `gate_verdict`, `guided_task_start`, `ha_action`, `home_state`, `image_crop`, `info_card`, `interactive_prompt`, `knowledge_query`, `llm_call`, `media_presign`, `media_window_poll`, `notification`, `novelty_gate`, `object_trend_analysis`, `person_identification`, `presence_query`, `quiz_start`, `region_presence`, `scene_analysis`, `semantic_memory_query`, `semantic_memory_write`, `signal_emit`, `verification`, `wait`. `media_window_poll` is the single camera polling step for both CTS and reCamera sources (select via its `source` config: `auto`, `cts`, or `recamera`). The former `cts_window_poll` and `recamera_media_poll` step types have been removed. `region_presence` tests person bboxes from `scene_detections` against configured normalized image-space regions (rects or polygons) without a model call; see `backend/steps/_region_geometry.py` for the coordinate-space rules. `signal_emit` writes a CC-local signal (e.g. `tea_intent_suspected`) via `SignalsService.emit()`, validated against `signal_config.CC_LOCAL_SIGNAL_KINDS`; it is the label store for shadow-mode detectors (DL10). `media_presign` resolves MinIO object names referenced in trigger or pipeline context (e.g. a `dementia_signal`'s evidence keyframes) into presigned URLs for downstream steps. `knowledge_query` asks the caregiver-approved knowledge documents a question through the same `KnowledgeQueryService` the voice agent uses (retrieval defaults follow `knowledge.retrieval_top_k` / `knowledge.min_similarity`) and emits `answer_text`, `has_answer`, and the retrieved `chunks`; `semantic_memory_query` reads camera scene observations instead. `novelty_gate` compares a CLIP embedding (e.g. `scene_analysis`'s `scene_embedding`) against the last one cached for its scope and emits `novel`/`distance`/`reason`, fail-open on a missing embedding; authoring pattern is `scene_analysis -> novelty_gate -> condition(novel == true) -> llm_call` (DL5/DL-M09).

Channels: `pwa_popup_text`, `pwa_realtime_ai`, `pwa_tts_announcement`, `telegram`, `eink`, `ha_speaker_tts`, `webhook`.

Filters: `room`, `time_range`, `day_of_week`, `person_presence`, `person_activity`, `room_transition`, `person_movement_memory`, `scene_contains`, `scene_trend`, `home_state`, `presence_status`, `presence_dwell`, `dementia_signal`.


## Execution observability

Use `GET /api/v1/workflows/{execution_id}/detail` for inspector data. It includes graph snapshot, timeline, skipped nodes, output ports, resolved configs, outputs, errors, and cancel or rerun flags.

Use `GET /api/v1/pipeline/runs` only for lightweight live or recent run lists. It is not the detail contract.

The admin UI surface is `/admin/executions`. `/admin/workflows` and `/admin/activity` are redirects.

Use `GET /api/v1/media/aggregators` and `/admin/camera-media` for live camera
buffer and rate-limit telemetry across both aggregation paths.

## Cross-repository contracts

- **Proto:** CTS owns `continuous-tracking/proto/`; its `make proto` regenerates
  `backend/integrations/proto/`. A proto change updates producers and consumers in both
  repositories in one change set; never hand-edit the bindings.
- **Settings coupling:** `cts.revision_horizon_s` mirrors CTS `resolver.revision_horizon_s`;
  change both together.
- **Face wire contract:** `backend/integrations/person_id_client.py` consumes
  person-identification-service; a `FaceDetection` field change lands in both repositories
  together.
- **Privacy zones:** CTS keeps zones only in memory and restores each camera's `privacy_zones`
  from `GET /api/v1/cts/cameras` at startup and on every config sync, so that field is part of
  the CTS contract. `PrivacyZoneIn`/`PrivacyZoneOut.policy` mirror CTS `PrivacyPolicy`; change
  both together.
- **Signal kinds:** wire kinds come from `cts-contracts`; CC-local kinds live in
  `backend/services/cts/signal_config.py`.
- **Wearables, RF nodes, and position sensors:** CC owns `wearable_devices`, `wearable_bindings`,
  `rf_nodes`, and `position_sensors` in PostgreSQL and serves `GET /api/v1/wearables/site-config`
  (permission token `wearables.site_config:read`, coordinates in metres on the active floor plan)
  for CTS `CCConfigSyncService` and RF ingress adapters. Closed wearable and position-sensor
  vocabularies (`FixKind`, `AdapterKind`, `WearState`, `MotionState`, `RfNodeRole`,
  `RangingTechnology`, `DeviceKind`, `PositionSensorModality`, and `cts_contracts.position_sensors`
  source helpers) live in `cts-contracts`; wire messages (`TagFix`, `AdapterCapability`,
  `AnonymousPositionTrack`) live in `continuous-tracking/proto/` and ride Redis Streams
  `wearable.fixes`, `wearable.capabilities`, and `position.tracks`.
- **Household presence stream:** `PresenceStatus` lives once in `cts_contracts.household`
  (`cts-contracts >= 0.4.0`); `HouseholdPresencePublisher` publishes protobuf `HouseholdPresence`
  (field `"presence"`, `backend/integrations/proto/continuoustracking/v1/household_pb2.py`) to
  `cc.household_presence` on change and every 60 s, failing closed (`roster_complete=false`) when
  person-id is unreachable.

## Claude Code guardrails

Start sessions in this directory (or `/cd` here): `.claude/settings.json` applies only from the
session's working directory. It sets `UV_FROZEN=1` and runs four hooks from `.claude/hooks/`:

- **Guard** (before each shell command): blocks whole-tree `ruff format` (`--check` is fine),
  `pytest` outside the project venv, and `uv run`/`uv sync` with `--upgrade` or `--no-frozen`.
- **Post-edit:** an em-dash in an edited `.md` file, a `ruff check` failure in `backend/`, or an
  ESLint failure in `frontend/src/` comes back to Claude as feedback.
- **Stop:** before finishing, a scan of the diff flags added em-dashes, `backend/uv.lock`
  churn, and whitespace-only file changes. It blocks once and never loops.
- **Session start:** branch, changed files, gates.

Machine-wide guards (live databases, the shared compose project, system pip) live in
`~/.claude/`. Run any blocked command yourself with `!` if it is intended. `make hooks-test` runs
the hook test table; it is part of `make check` and CI.

## Commands

```bash
uv run --project backend uvicorn backend.main:app --host 0.0.0.0 --port 8000 --reload
cd frontend && npm run dev
make install-hooks  # once per clone: versioned git hooks (.githooks/) incl. Git LFS
make release PART=patch  # bump, commit, and tag a release; commits never change the version
make check
make check-all
make check-android-remote  # sync + Gradle check on the Windows build PC (scripts/ccwin)
make check-android-live    # live instrumented tests on tablet and Google TV AVDs
make test-integration
make contracts   # re-export openapi.json + vocabularies.json after any contract change
make migrate
make migration
make migration-history
uv run --project backend pytest backend/tests/<area>/test_<file>.py -v
```

`make check` is the fast backend gate (core tests only). `make check-all` is the full gate: every backend test under `backend/tests` (including testcontainer-backed integration tests) plus the frontend legs. CI runs the same backend tree through `make coverage-gate`. Use `make check-all` before declaring any change done.

Android builds (`frontend/android/`) run on the Windows build host via `scripts/ccwin` (see `scripts/windows/README.md` and the machine-wide `windows-build-pc` skill), never on ARM64 Linux. `scripts/ccwin` supports opt-in Wake-on-LAN and shutdown (`wake`, `shutdown`, `sleep`, `--wake`, `--shutdown-if-woke`, `--shutdown`); use power commands only when explicitly authorized by the owner, and keep all host-specific settings in gitignored `scripts/ccwin.local.env`.
