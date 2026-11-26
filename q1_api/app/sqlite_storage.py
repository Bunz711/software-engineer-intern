"""SQLite 存储实现。

- 数据库路径来自 ``DATABASE_PATH``，默认仓库根目录 ``data/app.db``。
- 每次操作创建独立连接，避免 FastAPI 线程池中的连接复用问题。
- 审核状态更新与审核事件写入在同一个事务内完成。
- Q2 通过启动时增量迁移补齐 OCR 字段和 exports 表，保留 Q1 数据。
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
from .storage import (
    BatchNotFound,
    CaseNotFound,
    ExportConflict,
    OcrRetryNotAllowed,
    ReviewConflict,
)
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
    ocr_full_name TEXT,
    ocr_id_number TEXT,
    ocr_dob TEXT,
    ocr_issue_date TEXT,
    ocr_confidence REAL,
    ocr_error TEXT,
    ocr_failure_kind TEXT,
    ocr_attempts INTEGER NOT NULL DEFAULT 0,
    ocr_updated_at TEXT,
    processing_started_at TEXT,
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

CREATE TABLE IF NOT EXISTS exports (
    id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
    file_name TEXT NOT NULL,
    content_sha256 TEXT NOT NULL,
    idempotency_key TEXT NOT NULL UNIQUE,
    case_count INTEGER NOT NULL,
    delivery_status TEXT NOT NULL,
    delivery_attempts INTEGER NOT NULL DEFAULT 0,
    receipt_json TEXT,
    delivery_error TEXT,
    created_at TEXT NOT NULL,
    delivered_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_cases_batch_status
    ON cases (batch_id, status);

CREATE INDEX IF NOT EXISTS idx_case_reviews_case
    ON case_reviews (case_id);

CREATE INDEX IF NOT EXISTS idx_exports_batch
    ON exports (batch_id);
"""

# Q1 数据库升级到 Q2 时按需补齐的列。
_CASE_COLUMN_MIGRATIONS = {
    "ocr_full_name": "TEXT",
    "ocr_id_number": "TEXT",
    "ocr_dob": "TEXT",
    "ocr_issue_date": "TEXT",
    "ocr_confidence": "REAL",
    "ocr_error": "TEXT",
    "ocr_failure_kind": "TEXT",
    "ocr_attempts": "INTEGER NOT NULL DEFAULT 0",
    "ocr_updated_at": "TEXT",
    "processing_started_at": "TEXT",
}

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
    "ocr_full_name",
    "ocr_id_number",
    "ocr_dob",
    "ocr_issue_date",
    "ocr_confidence",
    "ocr_error",
    "ocr_failure_kind",
    "ocr_attempts",
    "ocr_updated_at",
    "processing_started_at",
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

RETRYABLE_OCR_KINDS = frozenset({"transient", "timeout", "network"})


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
        """创建表结构、执行增量迁移并启用 WAL。"""

        with self._connect() as connection:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.executescript(SCHEMA)
            _ensure_columns(connection, "cases", _CASE_COLUMN_MIGRATIONS)
            connection.commit()

    def ping(self) -> None:
        """执行一次最小查询，用于 readiness。"""

        with self._connect() as connection:
            connection.execute("SELECT 1").fetchone()

    def has_any_batch(self) -> bool:
        """是否已经存在至少一个批次。"""

        with self._connect() as connection:
            return connection.execute(
                "SELECT 1 FROM batches LIMIT 1"
            ).fetchone() is not None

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

    def reset_processing(self, batch_id: str | None = None) -> int:
        """把 processing case 重置为 pending。"""

        now = _now()
        where = "status = 'processing'"
        parameters: list[object] = []
        if batch_id is not None:
            where += " AND batch_id = ?"
            parameters.append(batch_id)

        with self._connect() as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                cursor = connection.execute(
                    f"""
                    UPDATE cases
                    SET status = 'pending', processing_started_at = NULL,
                        updated_at = ?
                    WHERE {where}
                    """,
                    (now, *parameters),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise
        return cursor.rowcount

    def prepare_batch_processing(self, batch_id: str) -> list[dict]:
        """回收孤儿 processing，领取全部 pending case。"""

        now = _now()
        with self._connect() as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                if connection.execute(
                    "SELECT 1 FROM batches WHERE id = ?", (batch_id,)
                ).fetchone() is None:
                    raise BatchNotFound(batch_id)

                # 单 worker 下，没有活动任务时仍处于 processing 的 case 是孤儿。
                connection.execute(
                    """
                    UPDATE cases
                    SET status = 'pending', processing_started_at = NULL,
                        updated_at = ?
                    WHERE batch_id = ? AND status = 'processing'
                    """,
                    (now, batch_id),
                )
                rows = connection.execute(
                    """
                    SELECT * FROM cases
                    WHERE batch_id = ? AND status = 'pending'
                    ORDER BY import_row ASC, id ASC
                    """,
                    (batch_id,),
                ).fetchall()

                if rows:
                    ids = [row["id"] for row in rows]
                    placeholders = ",".join("?" for _ in ids)
                    connection.execute(
                        f"""
                        UPDATE cases
                        SET status = 'processing', processing_started_at = ?,
                            updated_at = ?
                        WHERE id IN ({placeholders})
                        """,
                        (now, now, *ids),
                    )

                processing_rows = connection.execute(
                    """
                    SELECT * FROM cases
                    WHERE batch_id = ? AND status = 'processing'
                    ORDER BY import_row ASC, id ASC
                    """,
                    (batch_id,),
                ).fetchall()
                connection.commit()
            except Exception:
                connection.rollback()
                raise

        return [_case_to_dict(row) for row in processing_rows]

    def mark_ocr_done(
        self, case_id: str, fields: dict, attempts: int
    ) -> dict | None:
        """写入 OCR 成功字段并置为 ocr_done。"""

        now = _now()
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE cases
                SET ocr_full_name = ?, ocr_id_number = ?, ocr_dob = ?,
                    ocr_issue_date = ?, ocr_confidence = ?,
                    ocr_error = NULL, ocr_failure_kind = NULL,
                    ocr_attempts = ?, ocr_updated_at = ?,
                    status = 'ocr_done', processing_started_at = NULL,
                    updated_at = ?
                WHERE id = ? AND status = 'processing'
                """,
                (
                    fields["full_name"],
                    fields["id_number"],
                    fields["dob"],
                    fields["issue_date"],
                    fields["confidence"],
                    attempts,
                    now,
                    now,
                    case_id,
                ),
            )
            connection.commit()
        if cursor.rowcount != 1:
            return None
        return self.get_case(case_id)

    def mark_ocr_failed(
        self, case_id: str, kind: str, reason: str, attempts: int
    ) -> dict | None:
        """写入 OCR 失败原因并置为 ocr_failed。"""

        now = _now()
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE cases
                SET ocr_full_name = NULL, ocr_id_number = NULL, ocr_dob = NULL,
                    ocr_issue_date = NULL, ocr_confidence = NULL,
                    ocr_error = ?, ocr_failure_kind = ?, ocr_attempts = ?,
                    ocr_updated_at = ?, status = 'ocr_failed',
                    processing_started_at = NULL, updated_at = ?
                WHERE id = ? AND status = 'processing'
                """,
                (reason, kind, attempts, now, now, case_id),
            )
            connection.commit()
        if cursor.rowcount != 1:
            return None
        return self.get_case(case_id)

    def retry_ocr(self, case_id: str) -> dict:
        """把可重试的 ocr_failed case 重置为 pending。"""

        now = _now()
        with self._connect() as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                row = connection.execute(
                    "SELECT status, ocr_failure_kind FROM cases WHERE id = ?",
                    (case_id,),
                ).fetchone()
                if row is None:
                    raise CaseNotFound(case_id)
                if row["status"] != "ocr_failed":
                    raise OcrRetryNotAllowed(
                        f"case status is {row['status']}; "
                        "only ocr_failed cases can be retried"
                    )
                kind = row["ocr_failure_kind"]
                if kind not in RETRYABLE_OCR_KINDS:
                    raise OcrRetryNotAllowed(
                        f"OCR failure kind {kind!r} is not retryable; "
                        "correct the scan and re-import"
                    )

                connection.execute(
                    """
                    UPDATE cases
                    SET status = 'pending', ocr_full_name = NULL,
                        ocr_id_number = NULL, ocr_dob = NULL,
                        ocr_issue_date = NULL, ocr_confidence = NULL,
                        ocr_error = NULL, ocr_failure_kind = NULL,
                        ocr_attempts = 0, ocr_updated_at = NULL,
                        processing_started_at = NULL, updated_at = ?
                    WHERE id = ?
                    """,
                    (now, case_id),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise

        case = self.get_case(case_id)
        if case is None:  # pragma: no cover
            raise CaseNotFound(case_id)
        return case

    def get_cases_by_status(
        self, batch_id: str, status: str
    ) -> list[dict] | None:
        """返回批次内指定状态的全部 case。"""

        with self._connect() as connection:
            if connection.execute(
                "SELECT 1 FROM batches WHERE id = ?", (batch_id,)
            ).fetchone() is None:
                return None
            rows = connection.execute(
                """
                SELECT * FROM cases
                WHERE batch_id = ? AND status = ?
                ORDER BY import_row ASC, id ASC
                """,
                (batch_id, status),
            ).fetchall()
        return [_case_to_dict(row) for row in rows]

    def commit_export(
        self,
        batch_id: str,
        expected_case_ids: list[str],
        export: dict,
    ) -> dict:
        """原子校验并导出 case，创建 export 记录。"""

        now = _now()
        expected = set(expected_case_ids)
        with self._connect() as connection:
            try:
                connection.execute("BEGIN IMMEDIATE")
                if connection.execute(
                    "SELECT 1 FROM batches WHERE id = ?", (batch_id,)
                ).fetchone() is None:
                    raise BatchNotFound(batch_id)

                current = {
                    row["id"]
                    for row in connection.execute(
                        """
                        SELECT id FROM cases
                        WHERE batch_id = ? AND status = 'stage2_approved'
                        """,
                        (batch_id,),
                    )
                }
                if not expected or current != expected:
                    raise ExportConflict(
                        "stage2_approved cases changed; retry the export"
                    )

                placeholders = ",".join("?" for _ in expected_case_ids)
                updated = connection.execute(
                    f"""
                    UPDATE cases
                    SET status = 'exported', updated_at = ?
                    WHERE id IN ({placeholders}) AND status = 'stage2_approved'
                    """,
                    (now, *expected_case_ids),
                )
                if updated.rowcount != len(expected_case_ids):
                    raise ExportConflict(
                        "stage2_approved cases changed; retry the export"
                    )

                connection.execute(
                    """
                    INSERT INTO exports (
                        id, batch_id, file_name, content_sha256,
                        idempotency_key, case_count, delivery_status,
                        delivery_attempts, receipt_json, delivery_error,
                        created_at, delivered_at
                    ) VALUES (?, ?, ?, ?, ?, ?, 'pending', 0, NULL, NULL, ?, NULL)
                    """,
                    (
                        export["id"],
                        batch_id,
                        export["file_name"],
                        export["content_sha256"],
                        export["idempotency_key"],
                        export["case_count"],
                        export["created_at"],
                    ),
                )
                connection.commit()
            except Exception:
                connection.rollback()
                raise

        result = self.get_export(export["id"])
        if result is None:  # pragma: no cover
            raise RuntimeError("export was inserted but could not be read back")
        return result

    def get_export(self, export_id: str) -> dict | None:
        """返回 export 元数据与交付信息。"""

        with self._connect() as connection:
            row = connection.execute(
                "SELECT * FROM exports WHERE id = ?", (export_id,)
            ).fetchone()
        return _export_to_dict(row) if row else None

    def update_export_delivery(
        self,
        export_id: str,
        status: str,
        attempts: int,
        receipt: dict | None,
        error: str | None,
        delivered_at: str | None,
    ) -> dict | None:
        """更新 export 的交付状态。"""

        receipt_json = (
            json.dumps(receipt, ensure_ascii=False)
            if receipt is not None
            else None
        )
        with self._connect() as connection:
            cursor = connection.execute(
                """
                UPDATE exports
                SET delivery_status = ?, delivery_attempts = ?,
                    receipt_json = ?, delivery_error = ?, delivered_at = ?
                WHERE id = ?
                """,
                (status, attempts, receipt_json, error, delivered_at, export_id),
            )
            connection.commit()
        if cursor.rowcount != 1:
            return None
        return self.get_export(export_id)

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


def _ensure_columns(
    connection: sqlite3.Connection,
    table: str,
    columns: dict[str, str],
) -> None:
    """为已存在的表补齐缺失列；表名和列定义都来自代码常量。"""

    existing = {
        row["name"] for row in connection.execute(f"PRAGMA table_info({table})")
    }
    for name, definition in columns.items():
        if name not in existing:
            connection.execute(
                f"ALTER TABLE {table} ADD COLUMN {name} {definition}"
            )


def _case_to_dict(row: sqlite3.Row) -> dict:
    return {field: row[field] for field in CASE_FIELDS}


def _review_to_dict(row: sqlite3.Row) -> dict:
    return {field: row[field] for field in REVIEW_FIELDS}


def _export_to_dict(row: sqlite3.Row) -> dict:
    receipt = (
        json.loads(row["receipt_json"]) if row["receipt_json"] else None
    )
    return {
        "id": row["id"],
        "batch_id": row["batch_id"],
        "file_name": row["file_name"],
        "content_sha256": row["content_sha256"],
        "idempotency_key": row["idempotency_key"],
        "case_count": row["case_count"],
        "created_at": row["created_at"],
        "delivery": {
            "status": row["delivery_status"],
            "attempts": row["delivery_attempts"],
            "receipt": receipt,
            "error": row["delivery_error"],
            "delivered_at": row["delivered_at"],
        },
    }


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
