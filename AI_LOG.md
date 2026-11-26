# AI interaction record

## Interaction 1: Q1 core API and review state model

| Field | Description |
|---|---|
| Tool or model | Claude Code (AI coding agent) |
| Prompt or record | "读readme，拆解需求"; "先写Q1，grill-me"; followed by one-question-at-a-time decisions on storage, import, validation, uniqueness, review events, and response shapes. |
| Affected files | `q1_api/app/main.py`, `storage.py`, `sqlite_storage.py`, `validation.py`, `state_machine.py`, `q1_api/tests/*`, `q1_api/README.md`, `.gitignore`, `requirements.txt` |

### Adopted output

- SQLite behind a `Storage` protocol, with no `sqlite3` usage in routes.
- Multipart CSV import with row-level rejection reasons and physical CSV line numbers.
- Central review transition table, `stage2_rejected`, append-only `case_reviews`, and 409 conflicts.
- Case detail returning review history, plus a paginated case list.
- Tests covering dirty CSV counts, the successful lifecycle, and invalid transitions.

### Changes and rejected output

- Rejected a working MongoDB adapter in favor of a protocol-only abstraction; the user chose SQLite for execution.
- Rejected global `case_ref` uniqueness after it made the repeatable smoke test and re-upload workflow awkward; the final rule is batch-scoped uniqueness, recorded in `REFLECTION.md`.
- Rejected a debug endpoint for setting `ocr_done`; Q1 tests use a fixture-only storage write.
- Adjusted the duplicate policy so a later valid row can be accepted when the first occurrence was rejected.

## Interaction 2: Q2 OCR processing, recovery, and delivery

| Field | Description |
|---|---|
| Tool or model | Claude Code (AI coding agent) |
| Prompt or record | "开始Q2，也需要grill-me跟我确定需求"; decisions on background execution, retry policy, failure visibility, export format, delivery retries, and real mock-process tests. |
| Affected files | `q1_api/app/ocr_client.py`, `onboarding_client.py`, `processing.py`, `export_service.py`, `settings.py`, `storage.py`, `sqlite_storage.py`, `state_machine.py`, `main.py`, `q1_api/tests/test_q2_*`, `q2_integration/README.md` |

### Adopted output

- In-process `asyncio` batch processing with `processing` status, five-way concurrency, startup/orphan recovery, and task-registry cleanup.
- OCR timeout/retry policy (5s, 3 attempts, 0.5s/1s) and staff-visible failure kinds, reasons, and attempts.
- `retry-ocr` for retryable failures; `unreadable` scans require a corrected image.
- Exports with exact `stage2_approved` cases, atomic status transitions, a content/filename-derived idempotency key, bounded onboarding retries, receipts, and manual delivery retry.
- Real mock subprocess tests for OCR success/failure, timeout exhaustion, recovery, export, lost-response deduplication, and manual delivery retry.

### Changes and rejected output

- Rejected an external queue or second worker service; the user selected a single-worker in-process design.
- Rejected forcing mock failure rates to zero for the smoke test; the smoke script keeps default rates and performs bounded OCR/delivery retries.
- Rejected asynchronous export delivery and infinite retries; synchronous bounded delivery plus a manual retry endpoint was chosen.
- Changed the recovery test to force a deterministic slow-success mock so interrupted and clean runs could be compared by final fields and status.

## Interaction 3: Q3 deployment, failure fallbacks, and documentation

| Field | Description |
|---|---|
| Tool or model | Claude Code (AI coding agent) |
| Prompt or record | "先继续Q3，一样grill-me"; fixed-layout and failure-fallback constraints; commit-history questions|
| Affected files | `q3_deploy/Dockerfile`, `docker-compose.yml`, `nginx.conf`, `.env.example`, `RUNBOOK.md`, `scripts/backup.sh`, `scripts/smoke_test.sh`, `q3_deploy/README.md`, `q1_api/app/seed.py`, `q1_api/app/main.py`, `q1_api/app/processing.py`, `q1_api/app/export_service.py`, `q1_api/tests/test_q3_ops.py`, `REFLECTION.md`, `TOOLS.md`, `AI_LOG.md` |

### Adopted output

- Four-service Compose deployment with a named SQLite volume, healthchecks, dependency ordering, restart policy, and log rotation.
- API startup seeding, `/api/ready`, readiness self-heal, global exception logging, and guarded startup/shutdown.
- nginx body limit, API/OCR timeouts, preserved `/ocr/parse`, diagnostic reroutes, health endpoint, and JSON upstream-failure fallback.
- Online SQLite backup with `quick_check`, seven-file retention, and a tested stop/copy/start restore procedure.
- Smoke test that uploads through nginx, handles OCR/delivery retries, and prints the delivery receipt.
- Docker verification: clean-volume startup, 43/7 seed, smoke test, 413 body limit, 504 timeout, failure/restart recovery, backup retention, and restore.

### Changes and rejected output

- Rejected bind mounts in favor of the named volume and rejected a separate seed service because the fixed service names only allowed `api`, `mock_ocr`, `mock_onboarding`, and `nginx`.
- Rejected root-to-non-root entrypoint complexity; the API runs as root and this is recorded as a known limitation.
- Rejected online database replacement; restore stops the API, copies the backup, removes WAL/SHM, and verifies `quick_check`.
- Rejected direct mock-port exposure and added exact nginx diagnostic routes instead.
- Added readiness self-heal, nginx JSON error fallback, backup `quick_check`, and pre-restore safety backup after the failure-fallback review.
- Commit messages use the candidate's requested identity and contain no tool attribution; the AI usage disclosure lives in this document and `REFLECTION.md`.

## Interaction 4: Optional CI workflow

| Field | Description |
|---|---|
| Tool or model | Claude Code (AI coding agent) |
| Prompt or record | "option可以做一个ci"; implement the GitHub Actions optional task. |
| Affected files | `.github/workflows/ci.yml`, `REFLECTION.md`, `TOOLS.md`, `AI_LOG.md` |

### Adopted output

- A `tests` job on Python 3.12 installs `requirements.txt` and runs `python -m pytest q1_api/ -q`.
- A `compose-build` job copies `.env.example` to `.env`, validates `docker compose config -q`, and runs `docker compose build`.
- Workflow triggers on `push`, `pull_request`, and manual dispatch.

### Changes and rejected output

- Kept the optional CI task to the README-required tests and `docker compose build`; did not add a full Compose smoke run to CI because mock ports and probabilistic failures would make the workflow slower and less deterministic.
- Chose CI instead of the external partner API optional task.
- The workflow was validated locally (YAML parse, 45 tests, Compose config, image build); the actual GitHub Actions run requires the first push.
