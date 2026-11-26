"""批次 OCR 后台处理。

采用进程内 ``asyncio`` 任务 + ``processing`` 状态：

- ``/process`` 请求同步领取 pending case 后立即返回；
- 任务用信号量限制批次内并发；
- 单 worker 假设下，任务注册表是“是否仍在处理”的权威来源；
- 应用启动和任务异常结束都会把残留 ``processing`` 回收为 ``pending``。
"""

from __future__ import annotations

import asyncio
import logging

from .ocr_client import OcrClient, OcrFailure
from .settings import OcrSettings, get_ocr_settings
from .storage import Storage

logger = logging.getLogger(__name__)


class BatchProcessor:
    """管理每个批次最多一个后台 OCR 任务。"""

    def __init__(self) -> None:
        self._tasks: dict[str, asyncio.Task] = {}

    def is_active(self, batch_id: str) -> bool:
        task = self._tasks.get(batch_id)
        return task is not None and not task.done()

    def start_batch(self, batch_id: str, storage: Storage) -> bool:
        """领取 pending case 并启动后台任务；没有可处理项返回 False。"""

        if self.is_active(batch_id):
            return False

        # 先校验配置，避免在配置错误时把 case 标记为 processing 后又无法处理。
        get_ocr_settings()

        cases = storage.prepare_batch_processing(batch_id)
        if not cases:
            return False

        try:
            task = asyncio.create_task(self._run(batch_id, cases, storage))
        except Exception:
            storage.reset_processing(batch_id)
            raise
        self._tasks[batch_id] = task

        def _cleanup(done: asyncio.Task) -> None:
            # 只有当前任务才能清理，避免旧任务的回调误删新任务。
            if self._tasks.get(batch_id) is done:
                self._tasks.pop(batch_id, None)

        task.add_done_callback(_cleanup)
        return True

    async def _run(
        self,
        batch_id: str,
        cases: list[dict],
        storage: Storage,
    ) -> None:
        try:
            settings = get_ocr_settings()
            client = OcrClient(settings.url, settings.timeout_seconds)
            semaphore = asyncio.Semaphore(settings.concurrency)

            async def process_one(case: dict) -> None:
                async with semaphore:
                    await self._process_case(case, client, storage, settings)

            results = await asyncio.gather(
                *(process_one(case) for case in cases),
                return_exceptions=True,
            )
            for result in results:
                if isinstance(result, Exception):
                    logger.error("OCR case processing failed", exc_info=result)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("batch OCR task failed for %s", batch_id)
        finally:
            # 正常完成时没有 processing；异常/取消时回收残留，避免永久卡住。
            try:
                storage.reset_processing(batch_id)
            except Exception:  # pragma: no cover - 数据库故障时只能记录
                logger.exception("failed to reset processing cases for %s", batch_id)

    async def _process_case(
        self,
        case: dict,
        client: OcrClient,
        storage: Storage,
        settings: OcrSettings,
    ) -> None:
        case_id = case["id"]
        ocr_case_id = f"{case['batch_id']}:{case['case_ref']}"
        attempts = 0
        last_failure: OcrFailure | None = None

        for attempt in range(1, settings.max_attempts + 1):
            attempts = attempt
            try:
                fields = await client.parse_once(ocr_case_id, case["image_ref"])
            except asyncio.CancelledError:
                raise
            except OcrFailure as exc:
                last_failure = exc
                if not exc.retryable:
                    break
                if attempt < settings.max_attempts:
                    delay = settings.backoff_base_seconds * (2 ** (attempt - 1))
                    await asyncio.sleep(delay)
                continue
            except Exception as exc:  # pragma: no cover - 客户端已分类已知错误
                last_failure = OcrFailure(
                    "internal",
                    f"unexpected OCR error: {type(exc).__name__}: {exc}",
                    retryable=False,
                )
                break
            else:
                storage.mark_ocr_done(
                    case_id,
                    {
                        "full_name": fields.full_name,
                        "id_number": fields.id_number,
                        "dob": fields.dob,
                        "issue_date": fields.issue_date,
                        "confidence": fields.confidence,
                    },
                    attempts,
                )
                return

        if last_failure is None:  # pragma: no cover - max_attempts 至少为 1
            last_failure = OcrFailure(
                "internal", "OCR failed without a recorded reason", retryable=False
            )
        logger.warning(
            "OCR failed for %s (kind=%s, attempts=%d): %s",
            ocr_case_id,
            last_failure.kind,
            attempts,
            last_failure.reason,
        )
        storage.mark_ocr_failed(
            case_id,
            last_failure.kind,
            last_failure.reason,
            attempts,
        )

    async def shutdown(self) -> None:
        """取消所有后台任务；每个任务的 finally 会回收 processing。"""

        tasks = [task for task in self._tasks.values() if not task.done()]
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()


processor = BatchProcessor()
