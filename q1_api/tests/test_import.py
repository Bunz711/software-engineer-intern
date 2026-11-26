"""CSV 导入、校验与批次查询测试。"""

from __future__ import annotations

from pathlib import Path

SAMPLE_CSV = (
    Path(__file__).resolve().parents[2] / "data" / "account_applications.csv"
)


def test_sample_csv_counts_and_rejection_reasons(upload):
    """样例 50 行：43 接受、7 拒绝；badscan 行必须接受并留给 OCR 阶段。"""

    response = upload(
        SAMPLE_CSV.read_text(encoding="utf-8"),
        filename="account_applications.csv",
    )
    assert response.status_code == 201, response.text
    body = response.json()

    assert body["total_rows"] == 50
    assert body["accepted_rows"] == 43
    assert body["rejected_rows"] == 7
    assert len(body["rejected"]) == 7

    rejected = {item["row"]: item for item in body["rejected"]}
    assert set(rejected) == {6, 13, 18, 19, 28, 41, 48}

    assert "not a valid calendar date" in rejected[6]["reason"]
    assert "applicant_name is required" in rejected[13]["reason"]
    assert "duplicate case_ref 'APPL-2026-0007'" in rejected[18]["reason"]
    assert "row 8" in rejected[18]["reason"]
    assert "must use YYYY-MM-DD" in rejected[19]["reason"]
    assert "must use YYYY-MM-DD" in rejected[28]["reason"]
    assert "applicant_name is required" in rejected[41]["reason"]
    assert "duplicate case_ref 'APPL-2026-0031'" in rejected[48]["reason"]
    assert "row 32" in rejected[48]["reason"]

    assert body["case_counts"]["pending"] == 43
    for status in (
        "processing",
        "ocr_done",
        "stage1_approved",
        "stage1_rejected",
        "stage2_approved",
        "stage2_rejected",
        "ocr_failed",
        "exported",
    ):
        assert body["case_counts"][status] == 0

    # badscan 是 OCR 输入问题，不是导入错误。
    badscan_rows = {10, 17, 25, 38, 45}
    assert badscan_rows.isdisjoint(rejected)


def test_invalid_rows_combine_reasons_and_counts(create_batch):
    """一行多个错误合并成一条 rejected，统计按行计算。"""

    body = create_batch(
        "C1,Alice,TEST-ID-1,1990-01-01,2020-01-01,ok.jpg",
        "C2,,BAD-ID,1990-13-01,not-a-date,ok.jpg",
        "C3,Bob,TEST-ID-3,1990-01-01,2020-01-01,ok.jpg",
        "C1,Alice,TEST-ID-4,1990-01-01,2020-01-01,ok2.jpg",
        "C4,Dan,TEST-ID-5,2000-01-01,1999-01-01,ok.jpg",
        "C5,Eve,TEST-ID-6,2999-01-01,2020-01-01,ok.jpg",
        "C6,Frank,TEST-ID-7,1990-01-01,2999-01-01,ok.jpg",
    )

    assert body["total_rows"] == 7
    assert body["accepted_rows"] == 2
    assert body["rejected_rows"] == 5

    rejected = {item["row"]: item for item in body["rejected"]}
    assert set(rejected) == {3, 5, 6, 7, 8}

    combined = rejected[3]["reason"]
    assert "applicant_name is required" in combined
    assert "id_number must start with 'TEST-ID-'" in combined
    assert "dob is not a valid calendar date" in combined
    assert "issue_date must use YYYY-MM-DD" in combined

    assert "duplicate case_ref 'C1'" in rejected[5]["reason"]
    assert "first accepted at row 2" in rejected[5]["reason"]
    assert "issue_date must not be earlier than dob" in rejected[6]["reason"]
    assert "dob must not be in the future" in rejected[7]["reason"]
    assert "issue_date must not be in the future" in rejected[8]["reason"]


def test_duplicate_check_uses_accepted_rows(create_batch):
    """首条非法时不占用 case_ref，后续合法同 ref 行可以接受。"""

    body = create_batch(
        "C1,,BAD-ID,1990-01-01,2020-01-01,ok.jpg",
        "C1,Alice,TEST-ID-1,1990-01-01,2020-01-01,ok.jpg",
    )

    assert body["total_rows"] == 2
    assert body["accepted_rows"] == 1
    assert body["rejected_rows"] == 1
    assert body["rejected"][0]["row"] == 2
    assert "duplicate" not in body["rejected"][0]["reason"]


def test_structural_errors_return_400(client, upload):
    """表头缺失/重复、非 UTF-8、空文件属于文件级错误。"""

    response = upload("case_ref,applicant_name\nA,B\n")
    assert response.status_code == 400
    assert "missing required column" in response.json()["detail"]

    response = upload(
        "case_ref,case_ref,applicant_name,id_number,dob,issue_date,image_ref\n"
        "A,B,C,D,E,F,G\n"
    )
    assert response.status_code == 400
    assert "duplicate column" in response.json()["detail"]

    response = client.post(
        "/api/batches",
        files={"file": ("bad.csv", b"\xff\xfe\x00", "text/csv")},
    )
    assert response.status_code == 400
    assert "UTF-8" in response.json()["detail"]

    response = upload("")
    assert response.status_code == 400
    assert "empty" in response.json()["detail"]


def test_header_only_blank_lines_and_extra_columns(upload, make_csv):
    """只有表头是合法空批次；空行跳过；多余列的行拒绝。"""

    response = upload(make_csv())
    assert response.status_code == 201
    body = response.json()
    assert body["total_rows"] == 0
    assert body["accepted_rows"] == 0
    assert body["rejected_rows"] == 0
    assert body["case_counts"]["pending"] == 0

    response = upload(
        make_csv(
            "C1,Alice,TEST-ID-1,1990-01-01,2020-01-01,ok.jpg",
            "",
            "C2,Bob,TEST-ID-2,1991-01-01,2021-01-01,ok.jpg",
        )
    )
    body = response.json()
    assert body["total_rows"] == 2
    assert body["accepted_rows"] == 2
    assert body["rejected_rows"] == 0

    response = upload(
        make_csv("C1,Alice,TEST-ID-1,1990-01-01,2020-01-01,ok.jpg,extra")
    )
    body = response.json()
    assert body["total_rows"] == 1
    assert body["accepted_rows"] == 0
    assert body["rejected_rows"] == 1
    assert "expected at most 6" in body["rejected"][0]["reason"]


def test_pagination_filter_and_not_found(client, upload):
    """分页、状态过滤、参数边界与 404。"""

    body = upload(SAMPLE_CSV.read_text(encoding="utf-8")).json()
    batch_id = body["id"]

    response = client.get(f"/api/batches/{batch_id}/cases?page_size=10")
    assert response.status_code == 200
    page = response.json()
    assert page["total"] == 43
    assert page["page"] == 1
    assert page["page_size"] == 10
    assert len(page["items"]) == 10
    assert page["items"][0]["case_ref"] == "APPL-2026-0001"

    response = client.get(
        f"/api/batches/{batch_id}/cases?page=5&page_size=10"
    )
    assert len(response.json()["items"]) == 3

    response = client.get(
        f"/api/batches/{batch_id}/cases?page=6&page_size=10"
    )
    assert response.json()["items"] == []

    response = client.get(f"/api/batches/{batch_id}/cases?status=pending")
    assert response.json()["total"] == 43

    response = client.get(f"/api/batches/{batch_id}/cases?status=stage1_rejected")
    assert response.json()["total"] == 0

    response = client.get(f"/api/batches/{batch_id}/cases?status=bogus")
    assert response.status_code == 400
    assert "unknown status" in response.json()["detail"]

    response = client.get(f"/api/batches/{batch_id}/cases?page=0")
    assert response.status_code == 422

    response = client.get(f"/api/batches/{batch_id}/cases?page_size=101")
    assert response.status_code == 422

    response = client.get("/api/batches/does-not-exist")
    assert response.status_code == 404

    response = client.get("/api/batches/does-not-exist/cases")
    assert response.status_code == 404
