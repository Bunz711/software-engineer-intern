# Module 1: Core API

Implement the API in `app/` and tests in `tests/`. Keep the entry point importable as `app.main:app`. Organize database access, validation, and transition rules into modules within `app/`.

The [Module 1 requirements](../README.md#3-module-1-core-api) define endpoints, review behavior, and test coverage. The [repository layout](../README.md#2-fixed-structure-and-naming) defines fixed paths and names.

## Start the API

From the repository root:

```bash
python -m pip install -r requirements.txt
cd q1_api
uvicorn app.main:app --reload
```

The API uses SQLite by default. Set `DATABASE_PATH` to override the location; otherwise it reads and writes `../data/app.db` relative to `q1_api/` (the repository's `data/app.db`). The database file is created on startup.

The scaffold exposes `GET /api/health`. Q1 adds the batch import, batch detail, case listing, case detail, and review endpoints.

## Run tests

From the repository root:

```bash
python -m pytest q1_api/
```

Each test gets its own temporary SQLite database through `DATABASE_PATH`; the suite does not require Docker, MongoDB, or the mock services.

## Implementation notes

### Import

`POST /api/batches` uses **multipart upload** with the file field named `file`:

```bash
curl -sS -X POST http://localhost:8000/api/batches \
  -F 'file=@data/account_applications.csv'
```

Rows are validated individually. Accepted rows become `pending` cases; rejected rows are returned with the CSV physical line number (header is line 1) and a reason. `badscan` image references are accepted at import and are expected to fail later during OCR.

`case_ref` is unique **within a batch**, not globally. This was chosen so the same sample can be uploaded again without exhausting business references; the trade-off will be recorded in `REFLECTION.md`.

### Storage

Routes depend on the `Storage` protocol in `app/storage.py`. The only current implementation is `SqliteStorage` in `app/sqlite_storage.py`; a MongoDB adapter can be added later without changing routes. SQLite uses WAL, foreign keys, and `BEGIN IMMEDIATE` for review transitions plus audit-event writes in one transaction.

### Review states

```text
pending -> ocr_done -> stage1_approved -> stage2_approved -> exported
                    \-> stage1_rejected
stage1_approved -> stage2_rejected
pending -> ocr_failed
```

`stage1_rejected`, `stage2_rejected`, and `exported` are terminal. All transition rules live in `app/state_machine.py`; invalid transitions return HTTP `409` with a reason.

### Endpoints

| Method | Path | Purpose |
|---|---|---|
| `POST` | `/api/batches` | Multipart CSV import |
| `GET` | `/api/batches/{id}` | Batch summary and per-status counts |
| `GET` | `/api/batches/{id}/cases` | Paginated case list; `status`, `page`, `page_size` |
| `POST` | `/api/batches/{id}/process` | Start background OCR for pending cases |
| `POST` | `/api/batches/{id}/export` | Export stage 2 approvals and deliver |
| `GET` | `/api/cases/{id}` | Case detail plus OCR fields and review history |
| `POST` | `/api/cases/{id}/review` | Stage 1/2 approve or reject |
| `POST` | `/api/cases/{id}/retry-ocr` | Reset retryable OCR failures to pending |
| `GET` | `/api/exports/{id}` | Export metadata and delivery receipt |
| `GET` | `/api/exports/{id}/file` | Download the export CSV |
| `POST` | `/api/exports/{id}/deliver` | Retry delivery with the same idempotency key |
| `GET` | `/api/health` | Liveness |

Module 2 configuration, background-processing behavior, and export semantics are documented in [`q2_integration/README.md`](../q2_integration/README.md).

### Test seam

Q1 has no OCR endpoint. The success lifecycle test uses a test fixture that directly sets a case to `ocr_done`; production code exposes no debug endpoint. Q2 replaces this path with real OCR processing.
