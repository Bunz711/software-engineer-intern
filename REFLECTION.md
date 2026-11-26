# Implementation reflection

## 1. Design decisions

| Decision | Rationale |
|---|---|
| Database | SQLite, accessed through a single `Storage` protocol in `q1_api/app/storage.py`. The SQLite adapter is `SqliteStorage`; no route imports `sqlite3`. SQLite keeps `python -m pytest q1_api/` independent of Docker and external services and makes Q3 backup simple. MongoDB was considered but not implemented; a future adapter can implement the same protocol. |
| Background OCR processing | One in-process `asyncio` task per batch, started with `asyncio.create_task` after the `/process` request atomically claims `pending` cases as `processing`. A batch runs at most five cases concurrently. The API is designed for one uvicorn worker: startup resets orphaned `processing` cases to `pending`, a task exception/cancellation resets its batch, and calling `/process` when no task is active reclaims orphaned `processing` rows. No second service or external queue is introduced. |
| Review state machine | All states and transitions live in `q1_api/app/state_machine.py`. `case_reviews` is an append-only audit table written in the same transaction as the status update. `stage1_rejected`, `stage2_rejected`, and `exported` are terminal. |
| Delivery idempotency key | `sha256(batch_id + export_id + file_name + csv_sha256)`, computed once when the export is created and stored on the export. Retries reuse the key; different batches, export ids, filenames, or contents produce different keys. |
| `case_ref` uniqueness | Unique within a batch, not globally. Global uniqueness was considered but rejected: it makes the same sample impossible to upload again and breaks the required repeatable Q3 smoke test. The alternative and its trade-off are recorded here because the README requires it. |
| CSV import | Multipart upload with the field `file`. Rows are validated individually; `badscan` references are accepted at import and fail later at OCR, as required by Q2. |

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

### OCR recovery

A recovery run forced `OCR_HANG_RATE=1`, `OCR_HANG_SECONDS=1`, `OCR_FAIL_RATE=0`, `OCR_CONCURRENCY=5`, `OCR_MAX_ATTEMPTS=1`, and `OCR_TIMEOUT_SECONDS=5` so every readable image returned slowly and successfully while bad scans still returned 422.

| Run | Evidence |
|---|---|
| Clean run | `/debug/requests`: 43 attempts (`hang=38`, `unreadable=5`). Final batch: 38 `ocr_done`, 5 `ocr_failed`, 0 processing, 0 pending. Elapsed 8.55s. |
| Interrupted run | After 1.2s the worker was killed with SIGKILL. Database before kill: 5 `ocr_done`, 1 `ocr_failed`, **37 `processing`**. On restart the same database showed 5 `ocr_done`, 1 `ocr_failed`, **37 `pending`**. Reprocessing ended with 38 `ocr_done`, 5 `ocr_failed`. Elapsed 7.48s. |
| `/debug/requests` | 48 attempts (`hang=43`, `unreadable=5`). The extra attempts are retries for cases interrupted mid-flight; successful cases were not reprocessed. |
| Final comparison | The map of `case_ref -> (status, OCR fields, error, kind, attempts)` from the clean and recovered runs is **identical**. The recovered run did not lose or duplicate any case. |

The interrupted run left cases in an intermediate state, the restart reset them to `pending`, and a second `/process` completed them with the same final fields and status as the clean run.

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

This demonstrates that the lost response after ingestion did not create a duplicate ingestion.

### Backup retention

Not completed. Module 3, including `q3_deploy/scripts/backup.sh` and the required before/after file listing, has not been implemented.

## 4. AI-generated code requiring further review

The Q1/Q2 implementation and tests were generated with AI assistance (Claude Code) from the decisions confirmed during the session. They are not exempt from review. The highest-risk areas the candidate must be able to explain and inspect are:

| Area | Files | Review focus |
|---|---|---|
| SQLite schema, transactions, migration | `q1_api/app/sqlite_storage.py` | `BEGIN IMMEDIATE` usage, migration of an existing Q1 database, export/status atomicity |
| Async batch processing and recovery | `q1_api/app/processing.py` | Task registry, cancellation, startup/orphan reset, single-worker assumption |
| Export and idempotent delivery | `q1_api/app/export_service.py` | File-before-DB ordering, conflict handling, key derivation, retry loop |
| Validation rules | `q1_api/app/validation.py` | Required fields, date rules, duplicate handling, physical row numbers |
| State transitions | `q1_api/app/state_machine.py` | Transition table completeness and 409 reasons |
| Integration tests | `q1_api/tests/test_q2_*.py` | Real subprocess fixtures, forced failure rates, timeout-based tests |

No AI-generated code has been reviewed by a human beyond these tests; the candidate must review it before submission.

## 5. Incomplete work and known failures

### Not implemented

- Module 3: API Dockerfile, Compose services, nginx routing/timeouts, readiness checks, backup script, smoke test, and RUNBOOK.
- Optional task: neither the external partner API nor GitHub Actions CI has been chosen or implemented.
- `TOOLS.md` and `AI_LOG.md` are still templates. They must be completed before submission.
- Backup retention evidence is missing until Module 3 is implemented.

### Known limitations and known failures

- **Single worker only.** Startup/orphan recovery assumes one uvicorn process. Multiple workers could reset another worker's in-flight `processing` cases.
- **Synchronous export delivery.** The export request can wait up to about 16.5 seconds for delivery retries; there is no background delivery queue.
- **Pending retries need another process call.** If a case is reset by `retry-ocr` while a batch task is active, it waits until the next `/process` call.
- **No staff authentication or rate limiting.** The Q1/Q2 staff API is unauthenticated; the optional external API was not implemented.
- **No corrected-image update endpoint.** `unreadable` cases require a corrected scan and re-import as a new batch.
- **Export files are local.** `EXPORT_DIR` is a local directory; Q3 persistent storage is not configured yet.
- **Measurement is a single seeded run.** The observed OCR rates are not a statistically robust estimate; the mock's configured rates and observed rates differ.
- **No known Q1/Q2 functional test failures.** The suite is green: 40 tests pass. The only output is a local `pytest-asyncio` configuration warning and a Starlette/httpx deprecation warning; neither fails a test.

### Next steps with one additional day

1. Implement Module 3 end to end: Dockerfile, Compose health checks and startup order, nginx path/body/timeout configuration, SQLite backup with seven-file retention, smoke test, and RUNBOOK.
2. Choose and implement one optional task, preferably CI that runs pytest and `docker compose build`.
3. Complete `TOOLS.md` and `AI_LOG.md`, then run the clean-checkout verification commands and record the outputs.
4. Consider moving delivery retries to a background task and adding multi-worker-safe leases if the service is expected to scale horizontally.
