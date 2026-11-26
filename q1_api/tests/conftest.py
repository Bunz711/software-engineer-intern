"""测试公共夹具。

每个测试使用独立的临时 SQLite 文件；通过 ``DATABASE_PATH`` 环境变量隔离，
因此测试不依赖本地数据库或任何 mock 服务。
"""

from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app.main import app

CSV_HEADER = "case_ref,applicant_name,id_number,dob,issue_date,image_ref\n"


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "test.db"))
    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture()
def upload(client):
    """上传 CSV 的便捷函数。"""

    def _upload(text: str, filename: str = "applications.csv"):
        return client.post(
            "/api/batches",
            files={"file": (filename, text.encode("utf-8"), "text/csv")},
        )

    return _upload


@pytest.fixture()
def make_csv():
    """用表头 + 数据行拼接 CSV 文本。"""

    def _make(*rows: str) -> str:
        return CSV_HEADER + "\n".join(rows) + "\n"

    return _make


@pytest.fixture()
def create_batch(upload, make_csv):
    """创建批次并断言导入成功。"""

    def _create(*rows: str) -> dict:
        response = upload(make_csv(*rows))
        assert response.status_code == 201, response.text
        return response.json()

    return _create


@pytest.fixture()
def case_ids(client):
    """按导入顺序返回批次内所有 case id。"""

    def _ids(batch_id: str) -> list[str]:
        response = client.get(f"/api/batches/{batch_id}/cases?page_size=100")
        assert response.status_code == 200, response.text
        return [item["id"] for item in response.json()["items"]]

    return _ids


@pytest.fixture()
def set_case_status(client):
    """Q1 测试接缝：直接把 case 置为目标状态。

    Q1 没有 OCR 接口，成功生命周期测试需要从 ``ocr_done`` 开始；
    Q2 接入真实 OCR 后，这个夹具只用于构造非法转移场景。
    """

    def _set(case_id: str, status: str) -> None:
        path = os.environ["DATABASE_PATH"]
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with sqlite3.connect(path) as connection:
            connection.execute(
                "UPDATE cases SET status = ?, updated_at = ? WHERE id = ?",
                (status, now, case_id),
            )
            connection.commit()

    return _set
