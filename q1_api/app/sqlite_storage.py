"""SQLite 存储实现。

- 数据库路径来自 ``DATABASE_PATH``，默认仓库根目录 ``data/app.db``。
- 每次操作创建独立连接，避免 FastAPI 线程池中的连接复用问题。
- 审核状态更新与审核事件写入在同一个事务内完成。
"""

from __future__ import annotations

import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from .state_machine import STATUSES, next_review_status
from .storage import CaseNotFound, ReviewConflict
from .validation import ValidationResult

SCHEMA = """
CREATE TABLE IF NOT EXISTS batches (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    source_filename TEXT NOT NULL,
    total_rows INTEGER NOT NULL,
    accepted_rows INTEGER NOT NULL,
    rejected_rows INTEGER NOT NULL,
    rejected_details TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS cases (
    id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
    import_row INTEGER NOT NULL,
    case_ref TEXT NOT NULL,
    applicant_name TEXT NOT NULL,
    id_number TEXT NOT NULL,
    dob TEXT NOT NULL,
    issue_date TEXT NOT NULL,
    image_ref TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'pending',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE (batch_id, case_ref)
);

CREATE TABLE IF NOT EXISTS case_reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
    stage INTEGER NOT NULL CHECK (stage IN (1, 2)),
    decision TEXT NOT NULL CHECK (decision IN ('approve', 'reject')),
    from_status TEXT NOT NULL,
    to_status TEXT NOT NULL,
    decided_at TEXT NOT NULL,
    UNIQUE (case_id, stage)
);

CREATE INDEX IF NOT EXISTS idx_cases_batch_status
    ON cases (batch_id, status);

CREATE INDEX IF NOT EXISTS idx_case_reviews_case
    ON case_reviews (case_id);
"""

CASE_FIELDS = (
    "id",
    "batch_id",
    "import_row",
    "case_ref",
    "applicant_name",
    "id_number",
    "dob",
    "issue_date",
    "image_ref",
    "status",
    "created_at",
    "updated_at",
)

REVIEW_FIELDS = (
    "id",
    "stage",
    "decision",
    "from_status",
    "to_status",
    "decided_at",
)


class SqliteStorage:
    """SQLite 版 Storage 实现。"""

    def __init__(self, path: Path) -> None:
        self.path = path

    @classmethod
    def from_env(cls) -> "SqliteStorage":
        """按环境变量构造实例；每次调用都读取，便于测试隔离。"""

        configured = os.environ.get("DATABASE_PATH")
        if configured:
            return cls(Path(configured).expanduser())
        return cls(Path(__file__).resolve().parents[2] / "data" / "app.db")

    def init(self) -> None:
        """创建表结构并启用 WAL。"""

        with self._connect() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(SCHEMA)
            connection.commit()

    def create_batch(self, source_filename: str, parsed: ValidationResult) -> dict:
        """写入批次与合法 case。"""

        batch_id = str(uuid.uuid4())
        now = _now()
        rejected_payload = json.dumps(
            [
                {"row": item.row, "case_ref": item.case_ref, "reason": item.reason}
                for item in parsed.rejected
            ],
            ensure_ascii=False,
        )

        case_rows = [
            (
                str(uuid.uuid4()),
                batch_id,
                row.row_number,
                row.case_ref,
                row.applicant_name,
                row.id_number,
                row.dob,
                row.issue_date,
                row.image_ref,
                "pending",
                now,
                now,
            )
            for row in parsed.rows
        ]

        with self._connect() as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                connection.execute(
                    """
                    INSERT INTO batches (
                        id, created_at, source_filename, total_rows,
                        accepted_rows, rejected_rows, rejected_details
                    ) VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        batch_id,
                        now,
                        source_filename,
                        parsed.total_rows,
                        len(parsed.rows),
                        len(parsed.rejected),
                        rejected_payload,
                    ),
                )
                connection.executemany(
                    """
                    INSERT INTO cases (
                        id, batch_id, import_row, case_ref, applicant_name,
                        id_number, dob, issue_date, image_ref, status,
                        created_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    case_rows,
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise

        batch = self.get_batch(batch_id)
        if batch is None:  # pragma: no cover - 插入成功后不应发生
            raise RuntimeError("batch was inserted but could not be read back")
        return batch

    def get_batch(self, batch_id: str) -> dict | None:
        """返回批次详情、导入摘要和各状态 case 数量。"""

        with self._connect() as connection:
            batch = connection.execute(
                "SELECT * FROM batches WHERE id = ?", (batch_id,)
            ).fetchone()
            if batch is None:
                return None

            case_counts = {status: 0 for status in STATUSES}
            for row in connection.execute(
                """
                SELECT status, COUNT(*) AS count
                FROM cases
                WHERE batch_id = ?
                GROUP BY status
                """,
                (batch_id,),
            ):
                case_counts[row["status"]] = row["count"]

        return {
            "id": batch["id"],
            "created_at": batch["created_at"],
            "source_filename": batch["source_filename"],
            "total_rows": batch["total_rows"],
            "accepted_rows": batch["accepted_rows"],
            "rejected_rows": batch["rejected_rows"],
            "rejected": json.loads(batch["rejected_details"]),
            "case_counts": case_counts,
        }

    def list_cases(
        self,
        batch_id: str,
        status: str | None,
        page: int,
        page_size: int,
    ) -> tuple[int, list[dict]] | None:
        """分页列出 case，按 CSV 导入行号升序。"""

        with self._connect() as connection:
            if connection.execute(
                "SELECT 1 FROM batches WHERE id = ?", (batch_id,)
            ).fetchone() is None:
                return None

            where = "batch_id = ?"
            parameters: list[object] = [batch_id]
            if status:
                where += " AND status = ?"
                parameters.append(status)

            total = connection.execute(
                f"SELECT COUNT(*) FROM cases WHERE {where}", parameters
            ).fetchone()[0]
            rows = connection.execute(
                f"""
                SELECT * FROM cases
                WHERE {where}
                ORDER BY import_row ASC, id ASC
                LIMIT ? OFFSET ?
                """,
                (*parameters, page_size, (page - 1) * page_size),
            ).fetchall()

        return total, [_case_to_dict(row) for row in rows]

    def get_case(self, case_id: str) -> dict | None:
        """读取单个 case。"""

        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM cases WHERE id = ?", (case_id,)
            ).fetchone()
        return _case_to_dict(row) if row else None

    def get_case_with_reviews(self, case_id: str) -> dict | None:
        """读取 case 及其完整审核历史。"""

        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM cases WHERE id = ?", (case_id,)
            ).fetchone()
            if row is None:
                return None
            reviews = connection.execute(
                """
                SELECT id, stage, decision, from_status, to_status, decided_at
                FROM case_reviews
                WHERE case_id = ?
                ORDER BY id ASC
                """,
                (case_id,),
            ).fetchall()

        case = _case_to_dict(row)
        case["reviews"] = [_review_to_dict(review) for review in reviews]
        return case

    def apply_review(self, case_id: str, stage: int, decision: str) -> tuple[dict, dict]:
        """在一个写事务内完成状态转移和审核事件追加。"""

        now = _now()
        with self._connect() as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT status FROM cases WHERE id = ?", (case_id,)
                ).fetchone()
                if row is None:
                    raise CaseNotFound(case_id)

                current_status = row["status"]
                next_status = next_review_status(current_status, stage, decision)

                updated = connection.execute(
                    """
                    UPDATE cases
                    SET status = ?, updated_at = ?
                    WHERE id = ? AND status = ?
                    """,
                    (next_status, now, case_id, current_status),
                )
                if updated.rowcount != 1:
                    raise ReviewConflict(
                        "case status changed concurrently; reload and retry"
                    )

                cursor = connection.execute(
                    """
                    INSERT INTO case_reviews (
                        case_id, stage, decision, from_status, to_status, decided_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (case_id, stage, decision, current_status, next_status, now),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise

        case = self.get_case(case_id)
        if case is None:  # pragma: no cover - 更新成功后不应发生
            raise CaseNotFound(case_id)
        review = {
            "id": cursor.lastrowid,
            "stage": stage,
            "decision": decision,
            "from_status": current_status,
            "to_status": next_status,
            "decided_at": now,
        }
        return case, review

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """创建独立连接，开启外键与忙等待。"""

        self.path.parent.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=5.0)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        try:
            yield connection
        finally:
            connection.close()


def _case_to_dict(row: sqlite3.Row) -> dict:
    return {field: row[field] for field in CASE_FIELDS}


def _review_to_dict(row: sqlite3.Row) -> dict:
    return {field: row[field] for field in REVIEW_FIELDS}


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
