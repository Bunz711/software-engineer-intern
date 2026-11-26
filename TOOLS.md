# Tool usage record

| Tool or source | Use | Files materially influenced |
|---|---|---|
| Claude Code (AI coding agent) | Requirements grilling, implementation, tests, Docker/Compose verification, and documentation drafts | `q1_api/app/*`, `q1_api/tests/*`, `q3_deploy/*`, `REFLECTION.md`, `TOOLS.md`, `AI_LOG.md` |
| Repository READMEs and mock service implementations | OCR/account-opening contracts, failure injection behavior, fixed layout, test and submission requirements | `q1_api/app/ocr_client.py`, `q1_api/app/onboarding_client.py`, `q1_api/app/processing.py`, `q1_api/app/export_service.py`, `q1_api/tests/test_q2_*.py`, `q3_deploy/docker-compose.yml` |
| FastAPI, Starlette, httpx, pytest, and Pydantic reference knowledge | API route/dependency patterns, `TestClient`, request validation, async HTTP behavior | `q1_api/app/main.py`, `q1_api/tests/conftest.py`, `q1_api/app/*_client.py` |
| SQLite, Docker Compose, nginx, and Bash reference knowledge | WAL/backup behavior, healthchecks, `depends_on`, proxy path semantics, script error handling | `q1_api/app/sqlite_storage.py`, `q3_deploy/docker-compose.yml`, `q3_deploy/nginx.conf`, `q3_deploy/scripts/*.sh` |
| GitHub Actions reference knowledge | Workflow triggers, `actions/checkout`, `actions/setup-python`, pip cache, Compose build job | `.github/workflows/ci.yml` |
| Web search engines | Not used; implementation was driven by the repository contracts and local verification | Not applicable |

No external source code was copied into the submission. All external behavior was verified against the mock services in this repository.
