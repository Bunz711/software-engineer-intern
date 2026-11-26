"""Q2 OCR 集成、重试、进度与恢复测试（真实 mock 子进程）。"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone

import httpx
from fastapi.testclient import TestClient

from app.main import app

ROW1 = "C1,Alice,TEST-ID-1,1990-01-01,2020-01-01,ok1.jpg"
ROW2 = "C2,Bob,TEST-ID-2,1991-01-01,2021-01-01,ok2.jpg"
ROW3 = "C3,Carol,TEST-ID-3,1992-01-01,2022-01-01,ok3.jpg"
BAD = "C4,Dan,TEST-ID-4,1993-01-01,2023-01-01,id_badscan_4.jpg"


def _configure_ocr(monkeypatch, base_url: str, **overrides: str) -> None:
    monkeypatch.setenv("OCR_URL", f"{base_url}/ocr/parse")
    monkeypatch.setenv("OCR_TIMEOUT_SECONDS", "2")
    monkeypatch.setenv("OCR_MAX_ATTEMPTS", "2")
    monkeypatch.setenv("OCR_BACKOFF_BASE_SECONDS", "0.01")
    monkeypatch.setenv("OCR_CONCURRENCY", "5")
    for name, value in overrides.items():
        monkeypatch.setenv(name, value)


def _case_by_ref(client, batch_id: str, case_ref: str) -> dict:
    response = client.get(
        f"/api/batches/{batch_id}/cases?status=&page_size=100"
    )
    assert response.status_code == 200
    for item in response.json()["items"]:
        if item["case_ref"] == case_ref:
            return item
    raise AssertionError(f"case {case_ref} not found")


def test_ocr_success_and_unreadable(
    client,
    mock_servers,
    upload,
    make_csv,
    wait_for_batch_idle,
    monkeypatch,
):
    ocr = mock_servers(
        "mock_ocr/server.py",
        {"OCR_FAIL_RATE": "0", "OCR_HANG_RATE": "0"},
    )
    _configure_ocr(monkeypatch, ocr)

    body = upload(make_csv(ROW1, ROW2, BAD)).json()
    batch_id = body["id"]

    response = client.post(f"/api/batches/{batch_id}/process")
    assert response.status_code == 202, response.text
    assert response.json()["started"] is True

    batch = wait_for_batch_idle(batch_id)
    assert batch["case_counts"]["pending"] == 0
    assert batch["case_counts"]["processing"] == 0
    assert batch["case_counts"]["ocr_done"] == 2
    assert batch["case_counts"]["ocr_failed"] == 1

    done = client.get(
        f"/api/batches/{batch_id}/cases?status=ocr_done&page_size=100"
    ).json()["items"]
    assert len(done) == 2
    for item in done:
        assert item["ocr_full_name"].startswith("Test Applicant")
        assert item["ocr_id_number"].startswith("TEST-ID-")
        assert item["ocr_confidence"] is not None
        assert item["ocr_attempts"] == 1
        assert item["ocr_error"] is None
        assert item["ocr_failure_kind"] is None

    failed = client.get(
        f"/api/batches/{batch_id}/cases?status=ocr_failed&page_size=100"
    ).json()["items"][0]
    assert failed["ocr_failure_kind"] == "unreadable"
    assert "cannot read" in failed["ocr_error"]
    assert failed["ocr_attempts"] == 1

    requests = httpx.get(f"{ocr}/debug/requests", timeout=2).json()
    outcomes = [item["outcome"] for item in requests]
    assert outcomes.count("ok") == 2
    assert outcomes.count("unreadable") == 1
    assert len(outcomes) == 3


def test_ocr_transient_retries_then_fails(
    client,
    mock_servers,
    upload,
    make_csv,
    wait_for_batch_idle,
    monkeypatch,
):
    ocr = mock_servers(
        "mock_ocr/server.py",
        {"OCR_FAIL_RATE": "1", "OCR_HANG_RATE": "0"},
    )
    _configure_ocr(
        monkeypatch,
        ocr,
        OCR_MAX_ATTEMPTS="3",
        OCR_TIMEOUT_SECONDS="1",
    )

    body = upload(make_csv(ROW1)).json()
    batch_id = body["id"]
    assert client.post(f"/api/batches/{batch_id}/process").status_code == 202
    wait_for_batch_idle(batch_id)

    case = _case_by_ref(client, batch_id, "C1")
    assert case["status"] == "ocr_failed"
    assert case["ocr_failure_kind"] == "transient"
    assert case["ocr_attempts"] == 3
    assert "OCR HTTP 500" in case["ocr_error"]

    requests = httpx.get(f"{ocr}/debug/requests", timeout=2).json()
    assert [item["outcome"] for item in requests] == [
        "error_500",
        "error_500",
        "error_500",
    ]


def test_ocr_timeout_retries_then_fails(
    client,
    mock_servers,
    upload,
    make_csv,
    wait_for_batch_idle,
    monkeypatch,
):
    ocr = mock_servers(
        "mock_ocr/server.py",
        {
            "OCR_FAIL_RATE": "0",
            "OCR_HANG_RATE": "1",
            "OCR_HANG_SECONDS": "0.4",
        },
    )
    _configure_ocr(
        monkeypatch,
        ocr,
        OCR_TIMEOUT_SECONDS="0.1",
        OCR_MAX_ATTEMPTS="2",
    )

    body = upload(make_csv(ROW1)).json()
    batch_id = body["id"]
    assert client.post(f"/api/batches/{batch_id}/process").status_code == 202
    wait_for_batch_idle(batch_id)

    case = _case_by_ref(client, batch_id, "C1")
    assert case["status"] == "ocr_failed"
    assert case["ocr_failure_kind"] == "timeout"
    assert case["ocr_attempts"] == 2
    assert "timed out" in case["ocr_error"]

    requests = httpx.get(f"{ocr}/debug/requests", timeout=2).json()
    assert [item["outcome"] for item in requests] == ["hang", "hang"]


def test_process_progress_and_duplicate_start(
    client,
    mock_servers,
    upload,
    make_csv,
    wait_for_batch_idle,
    monkeypatch,
):
    ocr = mock_servers(
        "mock_ocr/server.py",
        {
            "OCR_FAIL_RATE": "0",
            "OCR_HANG_RATE": "1",
            "OCR_HANG_SECONDS": "0.5",
        },
    )
    _configure_ocr(
        monkeypatch,
        ocr,
        OCR_TIMEOUT_SECONDS="0.1",
        OCR_MAX_ATTEMPTS="1",
        OCR_CONCURRENCY="1",
    )

    body = upload(make_csv(ROW1, ROW2, ROW3)).json()
    batch_id = body["id"]

    response = client.post(f"/api/batches/{batch_id}/process")
    assert response.status_code == 202
    assert response.json()["started"] is True

    progress = client.get(f"/api/batches/{batch_id}").json()
    assert progress["case_counts"]["processing"] >= 1

    duplicate = client.post(f"/api/batches/{batch_id}/process")
    assert duplicate.status_code == 202
    assert duplicate.json()["started"] is False

    batch = wait_for_batch_idle(batch_id)
    assert batch["case_counts"]["ocr_failed"] == 3
    assert batch["case_counts"]["processing"] == 0


def test_retry_ocr_only_retryable_failures(
    client,
    mock_servers,
    upload,
    make_csv,
    wait_for_batch_idle,
    monkeypatch,
):
    failing_ocr = mock_servers(
        "mock_ocr/server.py",
        {"OCR_FAIL_RATE": "1", "OCR_HANG_RATE": "0"},
    )
    _configure_ocr(
        monkeypatch,
        failing_ocr,
        OCR_MAX_ATTEMPTS="1",
        OCR_TIMEOUT_SECONDS="1",
    )

    body = upload(make_csv(ROW1, BAD)).json()
    batch_id = body["id"]
    assert client.post(f"/api/batches/{batch_id}/process").status_code == 202
    wait_for_batch_idle(batch_id)

    normal = _case_by_ref(client, batch_id, "C1")
    unreadable = _case_by_ref(client, batch_id, "C4")
    assert normal["ocr_failure_kind"] == "transient"
    assert unreadable["ocr_failure_kind"] == "unreadable"

    response = client.post(f"/api/cases/{normal['id']}/retry-ocr")
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "pending"
    assert response.json()["ocr_error"] is None
    assert response.json()["ocr_attempts"] == 0

    response = client.post(f"/api/cases/{normal['id']}/retry-ocr")
    assert response.status_code == 409

    response = client.post(f"/api/cases/{unreadable['id']}/retry-ocr")
    assert response.status_code == 409
    assert "not retryable" in response.json()["detail"]

    # 换成成功 mock，验证重试后确实能进入 ocr_done。
    success_ocr = mock_servers(
        "mock_ocr/server.py",
        {"OCR_FAIL_RATE": "0", "OCR_HANG_RATE": "0"},
    )
    _configure_ocr(monkeypatch, success_ocr)
    assert client.post(f"/api/batches/{batch_id}/process").status_code == 202
    wait_for_batch_idle(batch_id)

    assert _case_by_ref(client, batch_id, "C1")["status"] == "ocr_done"
    assert _case_by_ref(client, batch_id, "C4")["status"] == "ocr_failed"


def test_orphan_processing_is_recovered(
    client,
    mock_servers,
    upload,
    make_csv,
    wait_for_batch_idle,
    set_case_status,
    monkeypatch,
):
    ocr = mock_servers(
        "mock_ocr/server.py",
        {"OCR_FAIL_RATE": "0", "OCR_HANG_RATE": "0"},
    )
    _configure_ocr(monkeypatch, ocr)

    body = upload(make_csv(ROW1)).json()
    batch_id = body["id"]
    case = _case_by_ref(client, batch_id, "C1")
    set_case_status(case["id"], "processing")

    response = client.post(f"/api/batches/{batch_id}/process")
    assert response.status_code == 202
    assert response.json()["started"] is True
    wait_for_batch_idle(batch_id)

    assert _case_by_ref(client, batch_id, "C1")["status"] == "ocr_done"


def test_process_unknown_batch_returns_404(client):
    response = client.post("/api/batches/missing/process")
    assert response.status_code == 404


def test_retry_ocr_unknown_case_returns_404(client):
    response = client.post("/api/cases/missing/retry-ocr")
    assert response.status_code == 404


def test_startup_resets_processing(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "restart.db"))
    header = "case_ref,applicant_name,id_number,dob,issue_date,image_ref\n"
    row = "C1,Alice,TEST-ID-1,1990-01-01,2020-01-01,ok.jpg\n"

    with TestClient(app) as first:
        response = first.post(
            "/api/batches",
            files={"file": ("applications.csv", (header + row).encode(), "text/csv")},
        )
        batch_id = response.json()["id"]
        case_id = first.get(
            f"/api/batches/{batch_id}/cases"
        ).json()["items"][0]["id"]

        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with sqlite3.connect(os.environ["DATABASE_PATH"]) as connection:
            connection.execute(
                "UPDATE cases SET status = 'processing', updated_at = ? WHERE id = ?",
                (now, case_id),
            )
            connection.commit()

    with TestClient(app) as second:
        assert second.get(f"/api/cases/{case_id}").json()["status"] == "pending"
