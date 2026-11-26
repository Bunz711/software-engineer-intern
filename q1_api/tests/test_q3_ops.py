"""Q3 运维接口：readiness 与启动播种的兜底行为。"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from app.main import app
from app.storage import get_storage

SAMPLE_CSV = (
    Path(__file__).resolve().parents[2] / "data" / "account_applications.csv"
)


def test_readiness_returns_ready(client):
    response = client.get("/api/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ready"}


def test_readiness_returns_503_when_database_ping_fails(client):
    class BrokenStorage:
        def ping(self) -> None:
            raise RuntimeError("database is unavailable")

    app.dependency_overrides[get_storage] = lambda: BrokenStorage()
    try:
        response = client.get("/api/ready")
    finally:
        app.dependency_overrides.clear()

    assert response.status_code == 503
    assert "database" in response.json()["detail"]


def test_seed_sample_runs_once(tmp_path, monkeypatch):
    database = tmp_path / "seed.db"
    monkeypatch.setenv("DATABASE_PATH", str(database))
    monkeypatch.setenv("SEED_SAMPLE", "true")
    monkeypatch.setenv("SAMPLE_CSV_PATH", str(SAMPLE_CSV))

    with TestClient(app) as first:
        assert first.get("/api/health").status_code == 200
        assert first.get("/api/ready").status_code == 200

    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM batches").fetchone()[0] == 1
        assert connection.execute("SELECT COUNT(*) FROM cases").fetchone()[0] == 43

    with TestClient(app) as second:
        assert second.get("/api/ready").status_code == 200

    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM batches").fetchone()[0] == 1


def test_invalid_ocr_config_does_not_leave_cases_processing(
    client, upload, make_csv, monkeypatch
):
    monkeypatch.setenv("OCR_CONCURRENCY", "0")
    body = upload(
        make_csv("C1,Alice,TEST-ID-1,1990-01-01,2020-01-01,ok.jpg")
    ).json()
    batch_id = body["id"]

    response = client.post(f"/api/batches/{batch_id}/process")
    assert response.status_code == 500
    assert response.json()["detail"] == "internal server error"

    batch = client.get(f"/api/batches/{batch_id}").json()
    assert batch["case_counts"]["processing"] == 0
    assert batch["case_counts"]["pending"] == 1


def test_seed_failure_does_not_stop_api(tmp_path, monkeypatch):
    database = tmp_path / "seed-failure.db"
    monkeypatch.setenv("DATABASE_PATH", str(database))
    monkeypatch.setenv("SEED_SAMPLE", "true")
    monkeypatch.setenv("SAMPLE_CSV_PATH", str(tmp_path / "missing.csv"))

    with TestClient(app) as test_client:
        assert test_client.get("/api/health").status_code == 200
        assert test_client.get("/api/ready").status_code == 200

    with sqlite3.connect(database) as connection:
        assert connection.execute("SELECT COUNT(*) FROM batches").fetchone()[0] == 0
