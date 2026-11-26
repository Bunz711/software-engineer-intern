"""case 详情与审核历史聚合测试。"""

from __future__ import annotations

ROW = "C1,Alice,TEST-ID-1,1990-01-01,2020-01-01,ok.jpg"


def test_case_detail_returns_case_and_empty_reviews(
    client, create_batch, case_ids
):
    body = create_batch(ROW)
    case_id = case_ids(body["id"])[0]

    response = client.get(f"/api/cases/{case_id}")
    assert response.status_code == 200
    detail = response.json()
    assert detail["id"] == case_id
    assert detail["case_ref"] == "C1"
    assert detail["status"] == "pending"
    assert detail["reviews"] == []


def test_case_detail_lists_review_history_after_reviews(
    client, create_batch, case_ids, set_case_status
):
    body = create_batch(ROW)
    case_id = case_ids(body["id"])[0]
    set_case_status(case_id, "ocr_done")

    for stage in (1, 2):
        response = client.post(
            f"/api/cases/{case_id}/review",
            json={"stage": stage, "decision": "approve"},
        )
        assert response.status_code == 200, response.text

    detail = client.get(f"/api/cases/{case_id}").json()
    assert detail["status"] == "stage2_approved"
    assert len(detail["reviews"]) == 2
    assert detail["reviews"][0]["stage"] == 1
    assert detail["reviews"][0]["from_status"] == "ocr_done"
    assert detail["reviews"][1]["stage"] == 2
    assert detail["reviews"][1]["from_status"] == "stage1_approved"
    assert detail["reviews"][1]["to_status"] == "stage2_approved"


def test_case_detail_not_found(client):
    response = client.get("/api/cases/missing")
    assert response.status_code == 404
