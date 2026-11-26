"""启动播种。

Compose 通过 ``SEED_SAMPLE=true`` 开启；数据库已有任何批次时跳过。
任何播种失败都只记录日志，不阻止 API 启动。
"""

from __future__ import annotations

import logging
import os
from pathlib import Path

from .storage import Storage
from .validation import parse_csv

logger = logging.getLogger(__name__)

_TRUTHY = {"1", "true", "yes", "on"}


def seed_sample_if_configured(storage: Storage) -> bool:
    """按环境变量播种样例 CSV；返回是否实际创建了批次。"""

    if os.environ.get("SEED_SAMPLE", "").strip().lower() not in _TRUTHY:
        return False

    try:
        if storage.has_any_batch():
            logger.info("sample seeding skipped: database already has batches")
            return False
    except Exception:
        logger.exception("sample seeding skipped: could not inspect batches")
        return False

    configured_path = os.environ.get("SAMPLE_CSV_PATH")
    if configured_path:
        sample_path = Path(configured_path).expanduser()
    else:
        sample_path = (
            Path(__file__).resolve().parents[2]
            / "data"
            / "account_applications.csv"
        )

    if not sample_path.is_file():
        logger.warning("sample seeding skipped: %s does not exist", sample_path)
        return False

    try:
        parsed = parse_csv(sample_path.read_bytes())
        batch = storage.create_batch(sample_path.name, parsed)
    except Exception:
        logger.exception("sample seeding failed; API will start without seed data")
        return False

    logger.info(
        "seeded sample batch %s: accepted=%d rejected=%d",
        batch["id"],
        batch["accepted_rows"],
        batch["rejected_rows"],
    )
    return True
