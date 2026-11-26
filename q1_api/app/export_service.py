"""导出 CSV 与开户交付。

- 只导出 stage2_approved case，并在同一事务里转为 exported。
- CSV 先写文件，再提交数据库；提交失败会删除文件。
- 交付使用同一幂等 key 有限重试；失败后可由手动接口继续重试。
"""

from __future__ import annotations

import asyncio
import csv
import hashlib
import io
import logging
import uuid
from datetime import datetime, timezone
from pathlib import Path

from .onboarding_client import OnboardingClient, OnboardingFailure
from .settings import OnboardingSettings
from .storage import BatchNotFound, Storage

logger = logging.getLogger(__name__)

EXPORT_COLUMNS = (
    "case_id",
    "case_ref",
    "applicant_name",
    "id_number",
    "dob",
    "issue_date",
    "image_ref",
    "ocr_full_name",
    "ocr_id_number",
    "ocr_dob",
    "ocr_issue_date",
    "ocr_confidence",
)


class NoApprovedCases(Exception):
    """批次内没有 stage2_approved case。"""


class ExportNotFound(Exception):
    """export id 不存在。"""


class ExportFileMissing(Exception):
    """export 记录存在，但 CSV 文件不在预期目录。"""


class ExportService:
    """创建导出、执行交付并记录 receipt。"""

    def __init__(
        self,
        storage: Storage,
        export_dir: Path,
        onboarding_settings: OnboardingSettings,
    ) -> None:
        self.storage = storage
        self.export_dir = export_dir
        self.settings = onboarding_settings

    async def create_export(self, batch_id: str) -> dict:
        """创建 CSV、转移 case 状态并尝试交付。"""

        cases = self.storage.get_cases_by_status(batch_id, "stage2_approved")
        if cases is None:
            raise BatchNotFound(batch_id)
        if not cases:
            raise NoApprovedCases("no stage2_approved cases to export")

        now = datetime.now(timezone.utc)
        created_at = now.isoformat(timespec="seconds")
        export_id = str(uuid.uuid4())
        file_name = (
            f"EXPORT-{batch_id[:8]}-"
            f"{now.strftime('%Y%m%dT%H%M%SZ')}-{export_id[:8]}.csv"
        )
        content = _build_csv(cases)
        content_sha256 = hashlib.sha256(content).hexdigest()
        idempotency_key = hashlib.sha256(
            f"{batch_id}:{export_id}:{file_name}:{content_sha256}".encode()
        ).hexdigest()

        file_path = self.export_dir / file_name
        try:
            self.export_dir.mkdir(parents=True, exist_ok=True)
            file_path.write_bytes(content)
        except Exception:
            logger.exception("failed to write export file %s", file_path)
            raise

        export_meta = {
            "id": export_id,
            "file_name": file_name,
            "content_sha256": content_sha256,
            "idempotency_key": idempotency_key,
            "case_count": len(cases),
            "created_at": created_at,
        }
        try:
            export = self.storage.commit_export(
                batch_id, [case["id"] for case in cases], export_meta
            )
        except Exception:
            logger.exception(
                "failed to commit export %s; removing %s", export_id, file_path
            )
            file_path.unlink(missing_ok=True)
            raise

        return await self._deliver(export, content)

    async def deliver(self, export_id: str) -> dict:
        """手动重试交付；已交付则直接返回原记录。"""

        export = self.storage.get_export(export_id)
        if export is None:
            raise ExportNotFound(export_id)
        if export["delivery"]["status"] == "delivered":
            return export

        file_path = self.export_dir / export["file_name"]
        if not file_path.is_file():
            logger.error("export file is missing for %s: %s", export_id, file_path)
            raise ExportFileMissing(str(file_path))
        try:
            content = file_path.read_bytes()
        except Exception:
            logger.exception("failed to read export file %s", file_path)
            raise
        return await self._deliver(export, content)

    async def _deliver(self, export: dict, content: bytes) -> dict:
        client = OnboardingClient(
            self.settings.url, self.settings.timeout_seconds
        )
        attempts = 0
        last_failure: OnboardingFailure | None = None

        for attempt in range(1, self.settings.max_attempts + 1):
            attempts = attempt
            try:
                receipt = await client.ingest_once(
                    export["file_name"],
                    content,
                    export["idempotency_key"],
                )
            except asyncio.CancelledError:
                raise
            except OnboardingFailure as exc:
                last_failure = exc
                if not exc.retryable:
                    break
                if attempt < self.settings.max_attempts:
                    delay = self.settings.backoff_base_seconds * (
                        2 ** (attempt - 1)
                    )
                    await asyncio.sleep(delay)
                continue
            except Exception as exc:  # pragma: no cover - 客户端已分类已知错误
                last_failure = OnboardingFailure(
                    "internal",
                    f"unexpected onboarding error: {type(exc).__name__}: {exc}",
                    retryable=False,
                )
                break
            else:
                logger.info(
                    "export %s delivered after %d attempt(s)",
                    export["id"],
                    attempts,
                )
                updated = self.storage.update_export_delivery(
                    export["id"],
                    "delivered",
                    attempts,
                    receipt,
                    None,
                    _now(),
                )
                return updated or export

        if last_failure is None:  # pragma: no cover - max_attempts 至少为 1
            last_failure = OnboardingFailure(
                "internal",
                "onboarding failed without a recorded reason",
                retryable=False,
            )
        logger.error(
            "export %s delivery failed after %d attempt(s): %s",
            export["id"],
            attempts,
            last_failure.reason,
        )
        updated = self.storage.update_export_delivery(
            export["id"],
            "delivery_failed",
            attempts,
            None,
            last_failure.reason,
            None,
        )
        return updated or export


def _build_csv(cases: list[dict]) -> bytes:
    buffer = io.StringIO(newline="")
    writer = csv.DictWriter(
        buffer,
        fieldnames=EXPORT_COLUMNS,
        lineterminator="\n",
    )
    writer.writeheader()
    for case in cases:
        writer.writerow(
            {
                "case_id": case["id"],
                "case_ref": case["case_ref"],
                "applicant_name": case["applicant_name"],
                "id_number": case["id_number"],
                "dob": case["dob"],
                "issue_date": case["issue_date"],
                "image_ref": case["image_ref"],
                "ocr_full_name": case["ocr_full_name"] or "",
                "ocr_id_number": case["ocr_id_number"] or "",
                "ocr_dob": case["ocr_dob"] or "",
                "ocr_issue_date": case["ocr_issue_date"] or "",
                "ocr_confidence": (
                    "" if case["ocr_confidence"] is None else case["ocr_confidence"]
                ),
            }
        )
    return buffer.getvalue().encode("utf-8")


def _now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")
