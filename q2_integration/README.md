# Module 2: OCR integration and export delivery

Add OCR, export, and delivery modules to `q1_api/app/`. Register the new endpoints on the existing `app.main:app` application. Keep the [fixed repository layout](../README.md#2-fixed-structure-and-naming).

Read the [Module 2 requirements](../README.md#4-module-2-ocr-integration-and-export-delivery), [OCR contract](../mock_ocr/README.md), and [account-opening contract](../mock_onboarding/README.md) before implementing the clients.

## Run without Docker

Start each service in a separate terminal from the repository root:

```bash
python3 mock_ocr/server.py
```

```bash
python3 mock_onboarding/server.py
```

```bash
cd q1_api
uvicorn app.main:app --reload
```

The API defaults to `http://localhost:9100/ocr/parse` and `http://localhost:9200/ingest`, so no configuration is required for the commands above.

## Configuration

All values are read from environment variables at request/task time.

| Variable | Default | Meaning |
|---|---|---|
| `OCR_URL` | `http://localhost:9100/ocr/parse` | OCR endpoint |
| `OCR_TIMEOUT_SECONDS` | `5` | One OCR request timeout |
| `OCR_MAX_ATTEMPTS` | `3` | Attempts per case, including the first |
| `OCR_BACKOFF_BASE_SECONDS` | `0.5` | Backoff base: 0.5s, 1s for attempts 1 and 2 |
| `OCR_CONCURRENCY` | `5` | Concurrent cases inside one batch |
| `ONBOARDING_URL` | `http://localhost:9200/ingest` | Account-opening ingestion endpoint |
| `ONBOARDING_TIMEOUT_SECONDS` | `5` | One delivery request timeout |
| `ONBOARDING_MAX_ATTEMPTS` | `3` | Delivery attempts, including the first |
| `ONBOARDING_BACKOFF_BASE_SECONDS` | `0.5` | Delivery backoff base |
| `EXPORT_DIR` | repository `data/exports` | CSV output directory |
| `DATABASE_PATH` | repository `data/app.db` | SQLite database |

## Background OCR

- `POST /api/batches/{id}/process` returns `202` immediately. It atomically claims `pending` cases as `processing`, then starts one in-process `asyncio` task for the batch.
- A batch has at most one active task; duplicate calls return `{"started": false, ...}`.
- The API is designed for **one uvicorn worker**. On startup all `processing` cases are returned to `pending`; when no task is active, orphan `processing` cases are also reclaimed. Task exceptions/cancellation reset any remaining `processing` cases.
- OCR retries use 5s timeouts, at most 3 attempts, and 0.5s/1s backoff. Only HTTP 500, timeouts, and network errors are retried. HTTP 422 (`badscan`) and HTTP 400 are terminal.
- `GET /api/batches/{id}` exposes `case_counts.processing` for progress. Case list/detail responses include OCR fields and `ocr_error`, `ocr_failure_kind`, `ocr_attempts`.
- `POST /api/cases/{id}/retry-ocr` resets only `transient`, `timeout`, and `network` failures to `pending`; `unreadable` scans must be corrected and re-imported.

## Export and delivery

- `POST /api/batches/{id}/export` exports exactly the current `stage2_approved` cases, transitions them to `exported`, writes a CSV to `EXPORT_DIR`, and attempts account-opening delivery.
- CSV columns: `case_id,case_ref,applicant_name,id_number,dob,issue_date,image_ref,ocr_full_name,ocr_id_number,ocr_dob,ocr_issue_date,ocr_confidence`.
- The export file name is `EXPORT-<batch short id>-<UTC time>-<export short id>.csv`.
- The idempotency key is `sha256(batch_id + export_id + file_name + csv_sha256)`. Retries of one export always reuse it; different exports always use a different key.
- Delivery retries use 5s timeouts, at most 3 attempts, and 0.5s/1s backoff. If all attempts fail, the export still returns `201` with `delivery.status = "delivery_failed"`; `POST /api/exports/{id}/deliver` retries with the same key.
- A lost response after ingestion is safe: the retry returns the original receipt with `deduplicated: true` and does not ingest the file again.
- `GET /api/exports/{id}` returns metadata and receipt; `GET /api/exports/{id}/file` downloads the CSV.
- Exporting a batch with no `stage2_approved` cases returns `409`.

## Tests

From the repository root:

```bash
python -m pytest q1_api/
```

Q2 tests start real `mock_ocr` and `mock_onboarding` subprocesses on random local ports, force deterministic failure rates (`0`/`1`), use short hang durations, and inspect `/debug/requests` and `/debug/deliveries`.
