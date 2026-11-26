"""测试公共夹具。

每个测试使用独立的临时 SQLite 文件；通过 ``DATABASE_PATH`` 环境变量隔离，
因此测试不依赖本地数据库或任何 mock 服务。
"""

from __future__ import annotations

import os
import socket
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.main import app

CSV_HEADER = "case_ref,applicant_name,id_number,dob,issue_date,image_ref\n"
REPO_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture()
def client(tmp_path, monkeypatch):
    monkeypatch.setenv("DATABASE_PATH", str(tmp_path / "test.db"))
    # 让全局异常处理器返回 JSON 500，而不是让 TestClient 把异常重新抛出。
    with TestClient(app, raise_server_exceptions=False) as test_client:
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


@pytest.fixture()
def mock_servers():
    """启动真实 mock 子进程，随机端口，测试结束统一清理。"""

    processes: list[subprocess.Popen] = []

    def _start(script: str, env: dict[str, str] | None = None) -> str:
        port = _free_port()
        process = subprocess.Popen(
            [sys.executable, str(REPO_ROOT / script), "--port", str(port)],
            cwd=str(REPO_ROOT),
            env={**os.environ, **(env or {})},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        processes.append(process)
        base_url = f"http://127.0.0.1:{port}"
        _wait_online(base_url + "/online")
        return base_url

    yield _start

    for process in reversed(processes):
        if process.poll() is None:
            process.terminate()
            try:
                process.wait(timeout=3)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(timeout=3)


@pytest.fixture()
def wait_for_batch_idle(client):
    """轮询批次，直到没有 processing case。"""

    def _wait(batch_id: str, timeout: float = 20.0) -> dict:
        deadline = time.monotonic() + timeout
        last = None
        while time.monotonic() < deadline:
            response = client.get(f"/api/batches/{batch_id}")
            assert response.status_code == 200, response.text
            last = response.json()
            if last["case_counts"].get("processing", 0) == 0:
                return last
            time.sleep(0.05)
        raise AssertionError(f"batch still processing: {last}")

    return _wait


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def _wait_online(url: str, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    last_error: Exception | None = None
    while time.monotonic() < deadline:
        try:
            response = httpx.get(url, timeout=0.2)
            if response.status_code == 200:
                return
        except Exception as exc:  # pragma: no cover - 启动期连接拒绝
            last_error = exc
        time.sleep(0.05)
    raise RuntimeError(f"mock service did not start at {url}: {last_error}")
