"""Q1 SQLite 库升级到 Q2 的增量迁移测试。"""

from __future__ import annotations

import sqlite3

from app.sqlite_storage import SqliteStorage

OLD_SCHEMA = """
CREATE TABLE batches (
    id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    source_filename TEXT NOT NULL,
    total_rows INTEGER NOT NULL,
    accepted_rows INTEGER NOT NULL,
    rejected_rows INTEGER NOT NULL,
    rejected_details TEXT NOT NULL
);

CREATE TABLE cases (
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

CREATE TABLE case_reviews (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    case_id TEXT NOT NULL REFERENCES cases(id) ON DELETE CASCADE,
    stage INTEGER NOT NULL,
    decision TEXT NOT NULL,
    from_status TEXT NOT NULL,
    to_status TEXT NOT NULL,
    decided_at TEXT NOT NULL,
    UNIQUE (case_id, stage)
);
"""


def test_q1_database_is_migrated_in_place(tmp_path):
    path = tmp_path / "q1.db"
    with sqlite3.connect(path) as connection:
        connection.executescript(OLD_SCHEMA)
        connection.execute(
            """
            INSERT INTO batches VALUES (
                'b1', '2026-01-01T00:00:00+00:00', 'old.csv',
                1, 1, 0, '[]'
            )
            """
        )
        connection.execute(
            """
            INSERT INTO cases (
                id, batch_id, import_row, case_ref, applicant_name,
                id_number, dob, issue_date, image_ref, status,
                created_at, updated_at
            ) VALUES (
                'c1', 'b1', 2, 'C1', 'Alice', 'TEST-ID-1',
                '1990-01-01', '2020-01-01', 'ok.jpg', 'pending',
                '2026-01-01T00:00:00+00:00', '2026-01-01T00:00:00+00:00'
            )
            """
        )
        connection.commit()

    storage = SqliteStorage(path)
    storage.init()

    with sqlite3.connect(path) as connection:
        case_columns = {
            row[1]
            for row in connection.execute("PRAGMA table_info(cases)")
        }
        tables = {
            row[0]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            )
        }

    for column in (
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
    ):
        assert column in case_columns
    assert "exports" in tables

    batch = storage.get_batch("b1")
    assert batch is not None
    assert batch["case_counts"]["pending"] == 1

    result = storage.list_cases("b1", None, 1, 20)
    assert result is not None
    total, items = result
    assert total == 1
    assert items[0]["id"] == "c1"
    assert items[0]["ocr_full_name"] is None
    assert items[0]["ocr_attempts"] == 0
    assert items[0]["processing_started_at"] is None
