# Module 3: Deployment and operations

Complete the supplied deployment stubs to meet the [Module 3 requirements](../README.md#5-module-3-deployment-and-operations).

| File | Required content |
|---|---|
| `Dockerfile` | API image, dependencies, application files, and startup command |
| `docker-compose.yml` | Services, persistent storage, health checks, and startup dependencies |
| `nginx.conf` | API and OCR routing, request-body limit, and proxy timeouts |
| `.env.example` | Environment variable names and non-secret example values |
| `scripts/backup.sh` | Database backup and retention of the seven most recent files |
| `scripts/smoke_test.sh` | One batch through import, OCR, both reviews, export, and delivery |
| `RUNBOOK.md` | Tested startup, log access, OCR diagnosis, and restore instructions |

The Compose build context for the API is the repository root. Dockerfile `COPY` paths use that context. The fixed service names are `api`, `mock_ocr`, `mock_onboarding`, and `nginx`; SQLite is stored in the named volume `api_data`.

## Configure and start

Run these commands from `q3_deploy/` after completing the deployment files:

```bash
cp .env.example .env
docker compose up --build -d
docker compose ps
curl -fsS http://localhost:8080/nginx-health
curl -fsS http://localhost:8080/api/ready
```

Expected: all four services are healthy and `/api/ready` returns `{"status":"ready"}`. On the first start, the API seeds the sample CSV (`SEED_SAMPLE=true`); the API log contains `seeded sample batch ... accepted=43 rejected=7`.

After startup, run the smoke test in another terminal from `q3_deploy/`:

```bash
bash scripts/smoke_test.sh
```

The smoke test requires `curl` and `python3` on the host for JSON parsing. It keeps the mock failure probabilities at their defaults and performs bounded OCR/delivery retries.

To reset the deployment and start from a clean named volume:

```bash
docker compose down -v
docker compose up --build -d
```

## Implementation notes

- **Readiness:** `/api/health` is liveness; `/api/ready` checks startup initialization and SQLite `SELECT 1`. Startup initialization is retried, and a failed initialization can self-heal on a later readiness check. The API stays up and reports 503 instead of crashing.
- **Seed:** `SEED_SAMPLE=true` imports the mounted-in-image sample only when the database has no batches. Seed failures are logged and do not stop the API.
- **nginx:** `client_max_body_size 10m`; `/api/` read timeout 60s; `/ocr/` read timeout 15s; `/ocr/parse` path preserved; exact `/ocr/online` and `/ocr/debug/requests` reroutes; upstream 502/504 converted to a JSON 503; `/nginx-health` for the container healthcheck.
- **Failure fallbacks:** API has a global logged 500 handler; OCR and delivery retries are bounded and recorded; `retry-ocr` and `/deliver` provide recovery; Compose uses healthchecks, `depends_on: condition: service_healthy`, `restart: unless-stopped`, and log rotation.
- **Backup/restore:** `backup.sh` runs the SQLite backup API inside `api`, verifies `PRAGMA quick_check`, and keeps seven files. Restore stops the API, copies a backup, removes `-wal/-shm`, starts the API, and verifies readiness and data; see `RUNBOOK.md`.
- **Limits:** the API is designed for one uvicorn worker and runs as root in the container. Compose does not restart an unhealthy-but-running container. These are recorded as known limitations in `REFLECTION.md`.

## Verification performed

A clean `docker compose down -v` + `docker compose up --build -d` produced a seeded batch with 43 accepted / 7 rejected rows, all services healthy, and a passing `bash scripts/smoke_test.sh` with a recorded account-opening receipt. The following were also verified: an 11 MB upload returns 413; a forced OCR hang returns 504 through nginx after 15.02s; stopping either mock leaves the API ready and records/retries the failure; nine backup runs retain seven files with `quick_check=ok`; and a restore removes a post-backup marker batch while preserving the pre-backup batch.
