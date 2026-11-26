"""审核状态机与 409 冲突测试。"""

from __future__ import annotations

import pytest

ROW1 = "C1,Alice,TEST-ID-1,1990-01-01,2020-01-01,ok1.jpg"
ROW2 = "C2,Bob,TEST-ID-2,1991-01-01,2021-01-01,ok2.jpg"


def _review(client, case_id: str, stage: int, decision: str):
    return client.post(
        f"/api/cases/{case_id}/review",
        json={"stage": stage, "decision": decision},
    )


def test_successful_lifecycle(client, create_batch, case_ids, set_case_status):
    """pending 不能审核；ocr_done 后 stage 1 -> stage 2 成功。"""

    body = create_batch(ROW1, ROW2)
    batch_id = body["id"]
    first, second = case_ids(batch_id)

    response = _review(client, first, 1, "approve")
    assert response.status_code == 409
    assert "pending" in response.json()["detail"]

    set_case_status(first, "ocr_done")

    response = _review(client, first, 1, "approve")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["case"]["status"] == "stage1_approved"
    assert payload["review"]["stage"] == 1
    assert payload["review"]["decision"] == "approve"
    assert payload["review"]["from_status"] == "ocr_done"
    assert payload["review"]["to_status"] == "stage1_approved"
    assert payload["review"]["decided_at"]

    response = _review(client, first, 2, "approve")
    assert response.status_code == 200, response.text
    payload = response.json()
    assert payload["case"]["status"] == "stage2_approved"
    assert payload["review"]["from_status"] == "stage1_approved"
    assert payload["review"]["to_status"] == "stage2_approved"

    detail = client.get(f"/api/cases/{first}").json()
    assert detail["status"] == "stage2_approved"
    assert [review["stage"] for review in detail["reviews"]] == [1, 2]

    batch = client.get(f"/api/batches/{batch_id}").json()
    assert batch["case_counts"]["stage2_approved"] == 1
    assert batch["case_counts"]["pending"] == 1
    assert batch["case_counts"]["stage1_approved"] == 0

    # 第二个 case 仍在 pending，不受影响。
    assert client.get(f"/api/cases/{second}").json()["status"] == "pending"


def test_rejection_is_terminal_at_both_stages(
    client, create_batch, case_ids, set_case_status
):
    """stage 1 与 stage 2 的拒绝都是终态，后续审核全部 409。"""

    body = create_batch(ROW1, ROW2)
    first, second = case_ids(body["id"])
    set_case_status(first, "ocr_done")
    set_case_status(second, "ocr_done")

    response = _review(client, first, 1, "reject")
    assert response.status_code == 200
    assert response.json()["case"]["status"] == "stage1_rejected"

    assert _review(client, first, 1, "approve").status_code == 409
    assert _review(client, first, 2, "approve").status_code == 409

    response = _review(client, second, 1, "approve")
    assert response.status_code == 200
    response = _review(client, second, 2, "reject")
    assert response.status_code == 200
    assert response.json()["case"]["status"] == "stage2_rejected"

    assert _review(client, second, 1, "approve").status_code == 409
    assert _review(client, second, 2, "approve").status_code == 409


@pytest.mark.parametrize(
    ("status", "stage", "decision", "needle"),
    [
        ("pending", 2, "approve", "stage 2 review requires stage1_approved"),
        ("processing", 1, "approve", "currently being processed"),
        ("ocr_done", 2, "approve", "stage 2 review requires stage1_approved"),
        ("ocr_failed", 1, "approve", "OCR failed"),
        ("stage1_rejected", 1, "approve", "terminal"),
        ("stage2_rejected", 2, "approve", "terminal"),
        ("exported", 1, "approve", "exported"),
        ("stage1_approved", 1, "approve", "stage 1 has already been decided"),
        ("stage2_approved", 2, "approve", "stage 2 has already been decided"),
        ("stage2_approved", 1, "approve", "stage 1 has already been decided"),
    ],
)
def test_invalid_transitions_return_409(
    client,
    create_batch,
    case_ids,
    set_case_status,
    status,
    stage,
    decision,
    needle,
):
    """覆盖 9 种非法转移，全部返回 409 且带可读原因。"""

    body = create_batch(ROW1)
    case_id = case_ids(body["id"])[0]
    set_case_status(case_id, status)

    response = _review(client, case_id, stage, decision)
    assert response.status_code == 409, response.text
    assert needle in response.json()["detail"]


def test_duplicate_stage1_decision_conflicts(
    client, create_batch, case_ids, set_case_status
):
    """同一阶段不能重复做决定，也不能改成相反决定。"""

    body = create_batch(ROW1)
    case_id = case_ids(body["id"])[0]
    set_case_status(case_id, "ocr_done")

    assert _review(client, case_id, 1, "approve").status_code == 200
    assert _review(client, case_id, 1, "approve").status_code == 409
    assert _review(client, case_id, 1, "reject").status_code == 409


def test_unknown_case_and_invalid_payload(client):
    """不存在的 case 是 404；非法 payload 是 422。"""

    response = _review(client, "missing", 1, "approve")
    assert response.status_code == 404

    response = client.post(
        "/api/cases/missing/review",
        json={"stage": 3, "decision": "approve"},
    )
    assert response.status_code == 422

    response = client.post(
        "/api/cases/missing/review",
        json={"stage": 1, "decision": "maybe"},
    )
    assert response.status_code == 422

    response = client.post("/api/cases/missing/review", json={"stage": 1})
    assert response.status_code == 422
