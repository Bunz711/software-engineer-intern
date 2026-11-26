"""Q2 导出、交付、幂等与文件下载测试（真实 mock 子进程）。"""

from __future__ import annotations

import csv
import hashlib
import io

import httpx

from app.export_service import EXPORT_COLUMNS

ROW1 = "C1,Alice,TEST-ID-1,1990-01-01,2020-01-01,ok1.jpg"
ROW2 = "C2,Bob,TEST-ID-2,1991-01-01,2021-01-01,ok2.jpg"
ROW3 = "C3,Carol,TEST-ID-3,1992-01-01,2022-01-01,ok3.jpg"


def _configure_ocr(monkeypatch, base_url: str) -> None:
    monkeypatch.setenv("OCR_URL", f"{base_url}/ocr/parse")
    monkeypatch.setenv("OCR_TIMEOUT_SECONDS", "2")
    monkeypatch.setenv("OCR_MAX_ATTEMPTS", "2")
    monkeypatch.setenv("OCR_BACKOFF_BASE_SECONDS", "0.01")
    monkeypatch.setenv("OCR_CONCURRENCY", "5")


def _configure_onboarding(monkeypatch, base_url: str, **overrides: str) -> None:
    monkeypatch.setenv("ONBOARDING_URL", f"{base_url}/ingest")
    monkeypatch.setenv("ONBOARDING_TIMEOUT_SECONDS", "1")
    monkeypatch.setenv("ONBOARDING_MAX_ATTEMPTS", "3")
    monkeypatch.setenv("ONBOARDING_BACKOFF_BASE_SECONDS", "0.01")
    for name, value in overrides.items():
        monkeypatch.setenv(name, value)


def _prepare_approved_cases(
    client,
    upload,
    make_csv,
    wait_for_batch_idle,
    monkeypatch,
    ocr_base_url: str,
    rows: list[str],
    approve: int,
) -> tuple[str, list[str]]:
    _configure_ocr(monkeypatch, ocr_base_url)
    body = upload(make_csv(*rows)).json()
    batch_id = body["id"]
    assert client.post(f"/api/batches/{batch_id}/process").status_code == 202
    wait_for_batch_idle(batch_id)

    cases = client.get(
        f"/api/batches/{batch_id}/cases?page_size=100"
    ).json()["items"]
    approved_ids: list[str] = []
    for case in cases[:approve]:
        first = client.post(
            f"/api/cases/{case['id']}/review",
            json={"stage": 1, "decision": "approve"},
        )
        assert first.status_code == 200, first.text
        second = client.post(
            f"/api/cases/{case['id']}/review",
            json={"stage": 2, "decision": "approve"},
        )
        assert second.status_code == 200, second.text
        approved_ids.append(case["id"])
    return batch_id, approved_ids


def test_export_creates_exact_csv_and_delivers(
    client,
    mock_servers,
    upload,
    make_csv,
    wait_for_batch_idle,
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "exports"))
    ocr = mock_servers(
        "mock_ocr/server.py",
        {"OCR_FAIL_RATE": "0", "OCR_HANG_RATE": "0"},
    )
    onboarding = mock_servers(
        "mock_onboarding/server.py",
        {"ONBOARDING_FAIL_RATE": "0", "ONBOARDING_LOST_RATE": "0"},
    )
    _configure_onboarding(monkeypatch, onboarding)

    batch_id, approved_ids = _prepare_approved_cases(
        client,
        upload,
        make_csv,
        wait_for_batch_idle,
        monkeypatch,
        ocr,
        [ROW1, ROW2, ROW3],
        approve=2,
    )

    response = client.post(f"/api/batches/{batch_id}/export")
    assert response.status_code == 201, response.text
    export = response.json()
    assert export["case_count"] == 2
    assert export["delivery"]["status"] == "delivered"
    assert export["delivery"]["attempts"] == 1

    receipt = export["delivery"]["receipt"]
    assert receipt["file_name"] == export["file_name"]
    assert receipt["sha256"] == export["content_sha256"]
    assert receipt["idempotency_key"] == export["idempotency_key"]
    assert receipt.get("deduplicated") in (None, False)

    file_response = client.get(f"/api/exports/{export['id']}/file")
    assert file_response.status_code == 200
    assert file_response.headers["content-type"].startswith("text/csv")
    assert (
        hashlib.sha256(file_response.content).hexdigest()
        == export["content_sha256"]
    )

    reader = csv.DictReader(io.StringIO(file_response.text))
    records = list(reader)
    assert reader.fieldnames == list(EXPORT_COLUMNS)
    assert len(records) == 2
    assert {record["case_id"] for record in records} == set(approved_ids)
    assert {record["case_ref"] for record in records} == {"C1", "C2"}

    batch = client.get(f"/api/batches/{batch_id}").json()
    assert batch["case_counts"]["exported"] == 2
    assert batch["case_counts"]["ocr_done"] == 1

    detail = client.get(f"/api/exports/{export['id']}")
    assert detail.status_code == 200
    assert detail.json()["delivery"]["status"] == "delivered"

    deliveries = httpx.get(
        f"{onboarding}/debug/deliveries", timeout=2
    ).json()
    assert len(deliveries) == 1
    assert deliveries[0]["idempotency_key"] == export["idempotency_key"]

    again = client.post(f"/api/batches/{batch_id}/export")
    assert again.status_code == 409
    assert "no stage2_approved" in again.json()["detail"]

    assert client.get("/api/exports/missing").status_code == 404
    assert client.get("/api/exports/missing/file").status_code == 404


def test_export_lost_response_retries_same_key(
    client,
    mock_servers,
    upload,
    make_csv,
    wait_for_batch_idle,
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "exports"))
    ocr = mock_servers(
        "mock_ocr/server.py",
        {"OCR_FAIL_RATE": "0", "OCR_HANG_RATE": "0"},
    )
    onboarding = mock_servers(
        "mock_onboarding/server.py",
        {
            "ONBOARDING_FAIL_RATE": "0",
            "ONBOARDING_LOST_RATE": "1",
            "ONBOARDING_LOST_SECONDS": "0.5",
        },
    )
    _configure_onboarding(
        monkeypatch,
        onboarding,
        ONBOARDING_TIMEOUT_SECONDS="0.1",
        ONBOARDING_MAX_ATTEMPTS="2",
    )

    batch_id, _ = _prepare_approved_cases(
        client,
        upload,
        make_csv,
        wait_for_batch_idle,
        monkeypatch,
        ocr,
        [ROW1],
        approve=1,
    )

    response = client.post(f"/api/batches/{batch_id}/export")
    assert response.status_code == 201, response.text
    export = response.json()
    assert export["delivery"]["status"] == "delivered"
    assert export["delivery"]["attempts"] == 2
    receipt = export["delivery"]["receipt"]
    assert receipt["deduplicated"] is True
    assert receipt["attempts"] == 2
    assert receipt["idempotency_key"] == export["idempotency_key"]

    deliveries = httpx.get(
        f"{onboarding}/debug/deliveries", timeout=2
    ).json()
    assert len(deliveries) == 1
    assert deliveries[0]["idempotency_key"] == export["idempotency_key"]


def test_export_delivery_failure_then_manual_retry(
    client,
    mock_servers,
    upload,
    make_csv,
    wait_for_batch_idle,
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "exports"))
    ocr = mock_servers(
        "mock_ocr/server.py",
        {"OCR_FAIL_RATE": "0", "OCR_HANG_RATE": "0"},
    )
    failing = mock_servers(
        "mock_onboarding/server.py",
        {"ONBOARDING_FAIL_RATE": "1", "ONBOARDING_LOST_RATE": "0"},
    )
    _configure_onboarding(
        monkeypatch,
        failing,
        ONBOARDING_MAX_ATTEMPTS="2",
        ONBOARDING_TIMEOUT_SECONDS="0.5",
    )

    batch_id, _ = _prepare_approved_cases(
        client,
        upload,
        make_csv,
        wait_for_batch_idle,
        monkeypatch,
        ocr,
        [ROW1],
        approve=1,
    )

    response = client.post(f"/api/batches/{batch_id}/export")
    assert response.status_code == 201, response.text
    export = response.json()
    assert export["delivery"]["status"] == "delivery_failed"
    assert export["delivery"]["attempts"] == 2
    assert "onboarding HTTP 500" in export["delivery"]["error"]
    assert httpx.get(f"{failing}/debug/deliveries", timeout=2).json() == []

    success = mock_servers(
        "mock_onboarding/server.py",
        {"ONBOARDING_FAIL_RATE": "0", "ONBOARDING_LOST_RATE": "0"},
    )
    _configure_onboarding(monkeypatch, success)

    retried = client.post(f"/api/exports/{export['id']}/deliver")
    assert retried.status_code == 200, retried.text
    retried_export = retried.json()
    assert retried_export["delivery"]["status"] == "delivered"
    assert (
        retried_export["delivery"]["receipt"]["idempotency_key"]
        == export["idempotency_key"]
    )
    deliveries = httpx.get(f"{success}/debug/deliveries", timeout=2).json()
    assert len(deliveries) == 1
    assert deliveries[0]["idempotency_key"] == export["idempotency_key"]

    # 已交付后再次调用不产生新的 ingestion。
    again = client.post(f"/api/exports/{export['id']}/deliver")
    assert again.status_code == 200
    assert len(
        httpx.get(f"{success}/debug/deliveries", timeout=2).json()
    ) == 1


def test_export_unknown_batch_returns_404(client, tmp_path, monkeypatch):
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "exports"))
    response = client.post("/api/batches/missing/export")
    assert response.status_code == 404


def test_deliver_unknown_export_returns_404(client):
    response = client.post("/api/exports/missing/deliver")
    assert response.status_code == 404


def test_export_without_approved_cases_returns_409(
    client,
    mock_servers,
    upload,
    make_csv,
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "exports"))
    onboarding = mock_servers(
        "mock_onboarding/server.py",
        {"ONBOARDING_FAIL_RATE": "0", "ONBOARDING_LOST_RATE": "0"},
    )
    _configure_onboarding(monkeypatch, onboarding)

    body = upload(make_csv(ROW1)).json()
    response = client.post(f"/api/batches/{body['id']}/export")
    assert response.status_code == 409
    assert "no stage2_approved" in response.json()["detail"]
    assert httpx.get(f"{onboarding}/debug/deliveries", timeout=2).json() == []


def test_different_exports_use_different_idempotency_keys(
    client,
    mock_servers,
    upload,
    make_csv,
    wait_for_batch_idle,
    monkeypatch,
    tmp_path,
):
    monkeypatch.setenv("EXPORT_DIR", str(tmp_path / "exports"))
    ocr = mock_servers(
        "mock_ocr/server.py",
        {"OCR_FAIL_RATE": "0", "OCR_HANG_RATE": "0"},
    )
    onboarding = mock_servers(
        "mock_onboarding/server.py",
        {"ONBOARDING_FAIL_RATE": "0", "ONBOARDING_LOST_RATE": "0"},
    )
    _configure_onboarding(monkeypatch, onboarding)

    first_batch, _ = _prepare_approved_cases(
        client,
        upload,
        make_csv,
        wait_for_batch_idle,
        monkeypatch,
        ocr,
        [ROW1],
        approve=1,
    )
    second_batch, _ = _prepare_approved_cases(
        client,
        upload,
        make_csv,
        wait_for_batch_idle,
        monkeypatch,
        ocr,
        [ROW2],
        approve=1,
    )

    first = client.post(f"/api/batches/{first_batch}/export").json()
    second = client.post(f"/api/batches/{second_batch}/export").json()
    assert first["idempotency_key"] != second["idempotency_key"]

    deliveries = httpx.get(
        f"{onboarding}/debug/deliveries", timeout=2
    ).json()
    assert len(deliveries) == 2
    assert {
        delivery["idempotency_key"] for delivery in deliveries
    } == {first["idempotency_key"], second["idempotency_key"]}
