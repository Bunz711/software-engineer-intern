# Implementation reflection

## 1. Design decisions

| Decision | Rationale |
|---|---|
| Database | SQLite, accessed through a single `Storage` protocol in `q1_api/app/storage.py`. The SQLite adapter is `SqliteStorage`; no route imports `sqlite3`. SQLite keeps `python -m pytest q1_api/` independent of Docker and external services and makes Q3 backup simple. MongoDB was considered but not implemented; a future adapter can implement the same protocol. |
| Background OCR processing | One in-process `asyncio` task per batch, started with `asyncio.create_task` after the `/process` request atomically claims `pending` cases as `processing`. A batch runs at most five cases concurrently. The API is designed for one uvicorn worker: startup resets orphaned `processing` cases to `pending`, a task exception/cancellation resets its batch, and calling `/process` when no task is active reclaims orphaned `processing` rows. No second service or external queue is introduced. |
| Review state machine | All states and transitions live in `q1_api/app/state_machine.py`. `case_reviews` is an append-only audit table written in the same transaction as the status update. `stage1_rejected`, `stage2_rejected`, and `exported` are terminal. |
| Delivery idempotency key | `sha256(batch_id + export_id + file_name + csv_sha256)`, computed once when the export is created and stored on the export. Retries reuse the key; different batches, export ids, filenames, or contents produce different keys. |
| `case_ref` uniqueness | Unique within a batch, not globally. Global uniqueness was considered but rejected: it makes the same sample impossible to upload again and breaks the repeatable Q3 smoke test. The alternative and its trade-off are recorded here because the README requires it. |
| CSV import | Multipart upload with the field `file`. Rows are validated individually; `badscan` references are accepted at import and fail later at OCR, as required by Q2. |
| Deployment and readiness | Docker Compose runs `api`, `mock_ocr`, `mock_onboarding`, and `nginx`; SQLite lives in the named volume `api_data:/data`. `/api/ready` checks startup state and SQLite `SELECT 1`; startup initialization is retried and readiness can self-heal initialization failures. No MongoDB service is used. |
| Backup and restore | `q3_deploy/scripts/backup.sh` uses the SQLite backup API inside the running API container, runs `PRAGMA quick_check`, and keeps seven timestamped files. Restore is a short stop/copy/start procedure with a pre-restore safety backup. |
| Failure handling | Startup, seeding, shutdown, background OCR, export, and delivery have caught/logged failure paths. A global exception handler logs tracebacks and returns JSON 500. nginx converts upstream 502/504 into a JSON 503 and rejects uploads above 10 MB with 413. Compose uses healthchecks, `depends_on: condition: service_healthy`, `restart: unless-stopped`, and log rotation. |

## 2. Mock observations and retry configuration

### Measurement method

One seeded run of the real `mock_ocr` service: `OCR_SEED=42`, `OCR_FAIL_RATE=0.20`, `OCR_HANG_RATE=0.10`, `OCR_HANG_SECONDS=600`. The API used `OCR_CONCURRENCY=1`, `OCR_TIMEOUT_SECONDS=5`, `OCR_MAX_ATTEMPTS=3`, and `OCR_BACKOFF_BASE_SECONDS=0.5`. Concurrency 1 keeps the mock's request sequence and seed reproducible. The sample CSV produced 43 imported cases: 38 readable and 5 deterministic `badscan` cases.

This is one small seeded sample, not a statistical estimate. The mock's configured probabilities and the observed rates are separate values.

### Observed outcomes

| Item | Measurement |
|---|---|
| OCR attempts | 63 |
| Attempt outcomes | `ok=35`, `error_500=13`, `hang=10`, `unreadable=5` |
| Attempt rates among 58 readable attempts | `ok=60.3%`, `error_500=22.4%`, `hang=17.2%` |
| Final case outcomes | 35 `ocr_done`, 8 `ocr_failed` (5 unreadable, 2 timeout, 1 transient 500) |
| Attempts per case | 1 attempt: 30 cases; 2 attempts: 6; 3 attempts: 7 |
| Wall-clock for the batch at concurrency 1 | 64.6 seconds |

The 500/hang rates are close enough to the configured 20%/10% for this small sample; retries make attempt-level rates somewhat different from case-level rates and are not independent samples.

### Timeout, retry limit, and exhausted retries

| Item | Decision |
|---|---|
| OCR timeout | 5 seconds per request. The mock's delayed outcome sleeps 600 seconds by default, so a 5-second timeout bounds a hung attempt and lets the worker move on; the batch above finished in 64.6 seconds at concurrency 1. |
| Retry limit | 3 attempts per case, including the first. Delay after attempts 1 and 2 is 0.5s and 1s. |
| Retried outcomes | HTTP 500, request timeout, and network errors. HTTP 422 (`badscan`) and HTTP 400 are terminal and are not retried. |
| Exhausted retries | The case becomes `ocr_failed` with `ocr_failure_kind`, `ocr_error`, and `ocr_attempts`. Staff can filter `GET /api/batches/{id}/cases?status=ocr_failed` and see the reason in the list/detail response. `POST /api/cases/{id}/retry-ocr` resets only `transient`, `timeout`, and `network` failures to `pending`; `unreadable` scans require a corrected image and re-import. |

## 3. Verification evidence

### Container deployment and smoke test

After deleting the named volume (`docker compose down -v`) and running `docker compose up --build -d` from `q3_deploy/`:

| Check | Result |
|---|---|
| Service health | `api`, `mock_ocr`, `mock_onboarding`, and `nginx` all reported healthy |
| Startup seed | `api` log: `seeded sample batch 5f424417-7629-4a67-bafa-fcfc6a1c3a7e: accepted=43 rejected=7` |
| Readiness | `GET /api/ready` -> `{"status":"ready"}` |
| nginx health | `GET /nginx-health` -> `ok` |
| OCR routing | `GET /ocr/online` -> `{"online": true}`; `GET /ocr/debug/requests` -> recorded attempts |
| OCR path preservation | `POST /ocr/parse` returned `TEST-ID-...`, `Test Applicant ...`, dates, and confidence |
| Upload limit | 11 MB upload to `/api/batches` -> HTTP `413` from nginx |
| Smoke test | Upload 43 accepted / 7 rejected; case approved at stages 1 and 2; export `5589d08e-688d-49d0-9d65-988644d62d8a`; delivery `DLV-0001`; key `3baf3fcf6a307beeb6862466cb627eba9d4a73b0d7f7d036ac738fe4a252c2b8`; final counts `ocr_done=34`, `ocr_failed=8`, `exported=1`; `smoke test passed` |

### Optional CI workflow

The optional task is implemented as `.github/workflows/ci.yml`. It runs on `push`, `pull_request`, and manual dispatch:

| Job | Steps |
|---|---|
| `tests` | Checkout, Python 3.12, install `requirements.txt`, `python -m pytest q1_api/ -q` |
| `compose-build` | Checkout, `cp .env.example .env` in `q3_deploy/`, `docker compose config -q`, `docker compose build` |

Local equivalent verification: the workflow YAML parsed, `python -m pytest q1_api/` passed 45 tests, `docker compose config -q` passed, and `docker compose build` built all three images.

### Clean clone verification

A local clone of commit `990d1e7` (the last application/CI code commit; the subsequent docs commit does not change application code) was verified independently:

| Check | Result |
|---|---|
| Clone HEAD and status | `990d1e7`; `git status` clean |
| Tests in clone | `python -m pytest q1_api/` -> 45 passed |
| Startup | `cp .env.example .env`; `docker compose up --build -d` -> `api`, `mock_ocr`, `mock_onboarding`, `nginx` healthy |
| Seed | `seeded sample batch 1b786fee-3c50-4d36-822a-cab450d343c6`: accepted=43 rejected=7 |
| Readiness | `GET /api/ready` -> `{"status":"ready"}` |
| Smoke test | Batch `bb81547d-1e02-4ab2-8f72-b9a0e1b64c63`; export `26d4705c-db68-41f7-a4c1-e479fd303b42`; delivery `DLV-0001`; key `c05da8931202a05a12995672eef0c864428b44505eaa1875dfc3261507e212ce`; `smoke test passed` |
| Clone status after run | Clean (only ignored `.env`/cache files) |

### OCR recovery

A recovery run forced `OCR_HANG_RATE=1`, `OCR_HANG_SECONDS=1`, `OCR_FAIL_RATE=0`, `OCR_CONCURRENCY=5`, `OCR_MAX_ATTEMPTS=1`, and `OCR_TIMEOUT_SECONDS=5` so every readable image returned slowly and successfully while bad scans still returned 422.

| Run | Evidence |
|---|---|
| Clean run | `/debug/requests`: 43 attempts (`hang=38`, `unreadable=5`). Final batch: 38 `ocr_done`, 5 `ocr_failed`, 0 processing, 0 pending. Elapsed 8.55s. |
| Interrupted run | After 1.2s the worker was killed with SIGKILL. Database before kill: 5 `ocr_done`, 1 `ocr_failed`, **37 `processing`**. On restart the same database showed 5 `ocr_done`, 1 `ocr_failed`, **37 `pending`**. Reprocessing ended with 38 `ocr_done`, 5 `ocr_failed`. Elapsed 7.48s. |
| `/debug/requests` | 48 attempts (`hang=43`, `unreadable=5`). The extra attempts are retries for cases interrupted mid-flight; successful cases were not reprocessed. |
| Final comparison | The map of `case_ref -> (status, OCR fields, error, kind, attempts)` from the clean and recovered runs is **identical**. The recovered run did not lose or duplicate any case. |

### Account-opening submission

A dedicated run used `ONBOARDING_LOST_RATE=1`, `ONBOARDING_LOST_SECONDS=120`, `ONBOARDING_TIMEOUT_SECONDS=5`, `ONBOARDING_MAX_ATTEMPTS=3`, and `ONBOARDING_BACKOFF_BASE_SECONDS=0.5`. The first delivery ingested the file and then delayed the receipt; the client timed out after 5 seconds, and the retry reused the same idempotency key.

| Item | Evidence |
|---|---|
| Export elapsed | 5.54s (one timeout plus one deduplicated retry) |
| Export delivery | `status=delivered`, `attempts=2` |
| Receipt | `delivery_id=DLV-0001`, `attempts=2`, `deduplicated=true`, `idempotency_key=78a72ff37e47bd072f4b69dd4f6dc561ac7b7840fd8d8669f5fa1c2c46749695` |
| `/debug/deliveries` | Exactly one ingestion record for the export, with the same key and `attempts=2` |
| File integrity | The downloaded CSV SHA-256 matched `content_sha256` on the export |
| Second export | `409`, `no stage2_approved cases to export` |

### Backup retention

Nine consecutive `bash scripts/backup.sh` runs produced timestamped files. Run 9 started with seven files and ended with seven files; the oldest file (`app-20261126T120807727420Z.db`) was removed and the six previous files plus the new file were retained:

```text
retained (7):
  app-20261126T120807969604Z.db
  app-20261126T120808217403Z.db
  app-20261126T120808459628Z.db
  app-20261126T120808704816Z.db
  app-20261126T120808945158Z.db
  app-20261126T120809184945Z.db
  app-20261126T120809433532Z.db
```

A later backup printed `backup: app-20261126T121144465649Z.db (quick_check=ok)`, and the live database also returned `ok` for `PRAGMA quick_check`.

### Restore

A marker batch (`8f51cf71-67f4-4ddd-b989-f049d3f19b28`) was created after the backup, then the API was stopped and restored from `app-20261126T120809433532Z.db`:

```text
marker batch is gone after restore (expected)
smoke batch is present after restore
api log: sample seeding skipped: database already has batches
api log: API startup complete; readiness is available
```

`PRAGMA quick_check` on the restored database returned `ok`. The test demonstrates that the restore replaces live data with the selected backup rather than leaving the marker behind.

### Failure fallback evidence

| Scenario | Observed result |
|---|---|
| OCR downstream stopped | `POST /api/batches/{id}/process` continued; case `Q3-FAIL-1` became `ocr_failed` with `kind=network`, `attempts=3`, error `OCR request failed: ConnectError: ...`; API stayed ready. After `mock_ocr` restarted, `retry-ocr` + `process` made the case `ocr_done`. |
| Account-opening downstream stopped | Export returned `201` with `delivery.status=delivery_failed`; API stayed ready. After `mock_onboarding` restarted, `POST /api/exports/{id}/deliver` delivered the same export with its original key. |
| Invalid OCR configuration | `OCR_CONCURRENCY=0` made `/process` return JSON `500`; the batch stayed `pending=1`, `processing=0`; API stayed ready. |
| nginx upstream OCR delay | A forced OCR hang returned HTTP `504` through nginx in `15.02s`, matching the configured 15-second read timeout. |
| nginx upstream down | With `mock_ocr` stopped, `/ocr/online` returned HTTP `503` with `application/json` body `{"detail":"upstream unavailable"}`. |
| Backup integrity | `backup.sh` runs `PRAGMA quick_check` on every new backup and removes an invalid target before retention. |

## 4. AI-generated code disclosure and review record

The Q1/Q2/Q3 implementation, tests, deployment files, and scripts were generated with AI assistance (Claude Code) from the decisions confirmed during the session. The candidate manually reviewed the submission once after the automated checks; the review found no blocking issues. The code remains AI-assisted, and the candidate must still be able to explain and inspect the highest-risk areas:

| Area | Files | Review focus |
|---|---|---|
| SQLite schema, transactions, migration | `q1_api/app/sqlite_storage.py` | `BEGIN IMMEDIATE` usage, migration of an existing Q1 database, export/status atomicity |
| Async batch processing and recovery | `q1_api/app/processing.py` | Task registry, cancellation, startup/orphan reset, single-worker assumption |
| Export and idempotent delivery | `q1_api/app/export_service.py` | File-before-DB ordering, conflict handling, key derivation, retry loop |
| Validation rules | `q1_api/app/validation.py` | Required fields, date rules, duplicate handling, physical row numbers |
| State transitions | `q1_api/app/state_machine.py` | Transition table completeness and 409 reasons |
| Startup seed and readiness | `q1_api/app/seed.py`, `q1_api/app/main.py` | Seed idempotence, readiness self-heal, global exception handler |
| Deployment | `q3_deploy/Dockerfile`, `docker-compose.yml`, `nginx.conf` | Healthchecks, dependency order, path preservation, body/timeout limits |
| Operations scripts | `q3_deploy/scripts/backup.sh`, `smoke_test.sh`, `RUNBOOK.md` | SQLite backup API, retention, restore procedure, smoke retry logic |
| Integration tests | `q1_api/tests/test_q2_*.py`, `test_q3_ops.py` | Real subprocess fixtures, forced failure rates, timeout-based tests |
| Optional CI workflow | `.github/workflows/ci.yml` | Python version, test command, `.env` preparation, Compose build context |

The candidate's manual review covered the Q1–Q3 implementation, tests, and deployment files after the automated checks. No blocking issues were found. The code remains AI-assisted; any future changes should be reviewed and explained in the same way.

## 5. Incomplete work and known failures

### Not implemented

- Optional task: the external partner API was not chosen. The CI optional task is implemented in `.github/workflows/ci.yml`.
- There is no scheduled backup job; `backup.sh` is manual.
- There is no automatic restore or automatic failover to a secondary database/upstream.

`TOOLS.md` and `AI_LOG.md` have been completed with the tool usage and interaction records.

### Fallback coverage and residual gaps

| Layer | Fallback in place | Residual gap |
|---|---|---|
| nginx | 10 MB body limit with 413; 60s API / 15s OCR read timeouts; upstream 502/504 -> JSON 503; `/nginx-health`; `restart: unless-stopped` | Single upstream, no secondary failover; nginx config errors can only be fixed by redeploy |
| Compose | Healthchecks; `depends_on: condition: service_healthy`; restart on exit; log rotation | Compose does not restart an unhealthy-but-running container; an operator or external supervisor is needed |
| API process | Global exception handler; startup init retries; `/api/ready` 503 and one-shot readiness self-heal; seed/shutdown guarded | A persistent DB outage keeps the process alive but unready until the DB recovers or an operator intervenes |
| SQLite | WAL; `busy_timeout`; transactional writes; backups run `quick_check` | Disk-full and corruption are not auto-repaired; restore from backup is the recovery path. Readiness uses `SELECT 1`, which does not prove writes will succeed |
| Seed | Missing/invalid sample is logged and API continues | A failed seed leaves the database empty; no retry loop beyond readiness self-heal |
| OCR | 3 attempts with backoff; terminal/failure reasons stored; retry endpoint; orphan/startup reset; task `finally` resets processing; warnings logged | Single worker only; no distributed queue |
| Export/delivery | File/DB cleanup; same-key delivery retries; `delivery_failed` + manual `/deliver`; receipt recorded; errors logged | Delivery is synchronous (request may wait about 16.5s); a lost export file cannot be regenerated from the API today |
| Backup/restore | `trap ERR`; partial backup removal; `quick_check`; retain 7; pre-restore safety backup documented | Manual procedure; no scheduling or automatic verification of restoration |
| Smoke test | `trap ERR`; bounded OCR/delivery retries; non-zero exit on failure | Failure does not roll back created data or the export |

### Known failures

- No known Q1/Q2/Q3 functional test failures. `python -m pytest q1_api/` reports **45 passed**. The only output is a local `pytest-asyncio` configuration warning and a Starlette/httpx deprecation warning; neither fails a test.
- Docker verification used a local Docker Desktop daemon. A clean named-volume start, smoke test, backup retention, restore, and the failure scenarios above were executed successfully.
- A separate local clone of the current code commit passed pytest, Compose startup, seeding, readiness, and the smoke test; see the clean clone verification above.

### Next steps with one additional day

1. Push the repository and confirm the GitHub Actions workflow is green for the final commit.
2. Add authentication/rate limiting for the staff API and, if chosen, the external partner API.
3. Move delivery retries to a background task and add multi-worker-safe leases if horizontal scaling is required.
4. Add scheduled backups, backup verification alerts, and a tested runbook for disk-full/corrupt-database recovery.
