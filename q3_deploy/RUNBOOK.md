# Operations runbook

Run commands from `q3_deploy/` unless noted.

## Start the system

```bash
cp .env.example .env
docker compose up --build -d
docker compose ps
curl -fsS http://localhost:8080/nginx-health
curl -fsS http://localhost:8080/api/ready
bash scripts/smoke_test.sh
```

Expected: `api` is healthy, `/api/ready` returns `{"status":"ready"}`, and the smoke test ends with `smoke test passed`. The first API startup seeds `data/account_applications.csv` when the database has no batches; check `docker compose logs api | grep 'seeded sample batch'`.

## Read logs

```bash
docker compose logs --tail=100 api mock_ocr mock_onboarding nginx
docker compose logs -f api
```

Trace a batch/export through `api` logs by its id. Seed messages contain `seeded sample batch`; OCR failures contain `OCR failed for <batch>:<case_ref>`; delivery results contain `delivered` or `delivery failed`; unhandled errors contain `unhandled exception`.

## Diagnose OCR failures

```bash
curl -fsS http://localhost:8080/ocr/online
curl -fsS http://localhost:8080/ocr/debug/requests | head -c 2000
curl -fsS "http://localhost:8080/api/batches/<batch_id>"
curl -fsS "http://localhost:8080/api/batches/<batch_id>/cases?status=ocr_failed&page_size=100"
docker compose logs --tail=100 mock_ocr api
```

For `transient`, `timeout`, or `network` failures, retry the case and process the batch again:

```bash
curl -fsS -X POST http://localhost:8080/api/cases/<case_id>/retry-ocr
curl -fsS -X POST http://localhost:8080/api/batches/<batch_id>/process
```

For `unreadable` (`badscan`), retry cannot help. Correct the scan and re-import it as a new batch; `case_ref` is unique per batch, so a new batch is accepted.

## Back up and restore

Back up while the API is running:

```bash
bash scripts/backup.sh
docker compose exec -T api ls -1t /data/backups | head
```

The script writes `/data/backups/app-<UTC timestamp>.db` and keeps the seven newest files. Before a restore, create a safety backup of the current database:

```bash
bash scripts/backup.sh
```

Restore requires a short write outage:

```bash
docker compose stop api
docker compose run --rm --no-deps --entrypoint sh api -c \
  'cp /data/backups/app-<timestamp>.db /data/app.db && rm -f /data/app.db-wal /data/app.db-shm'
docker compose up -d api
docker compose exec -T api python -c \
  "import sqlite3; print(sqlite3.connect('/data/app.db').execute('PRAGMA quick_check').fetchone()[0])"
curl -fsS http://localhost:8080/api/ready
curl -fsS http://localhost:8080/api/batches/<known_batch_id>
```

Expected: readiness returns `{"status":"ready"}` and the known batch is present. During the outage nginx returns a JSON 503 for upstream failures. If the restore copy fails, keep the backup and repeat the step; do not start the API with a partially copied database. If the restored file is unusable, restore the safety backup created immediately before this procedure.
