"""存储抽象。

路由只依赖 ``Storage`` 协议，不直接接触 SQLite。当前只提供 SQLite 实现；
未来接入 MongoDB 时，实现同一协议即可替换。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    from .validation import ValidationResult


class CaseNotFound(Exception):
    """指定的 case id 不存在。"""


class BatchNotFound(Exception):
    """指定的 batch id 不存在。"""


class ReviewConflict(Exception):
    """读取状态后、更新前状态被其他请求改变。"""


class ExportConflict(Exception):
    """导出提交时，stage2_approved case 集合已发生变化。"""


class OcrRetryNotAllowed(Exception):
    """当前 case 状态或失败类型不允许重试 OCR。"""


class Storage(Protocol):
    """批次、case 与审核事件的持久化接口。"""

    def init(self) -> None:
        """创建或迁移存储结构。"""

    def create_batch(self, source_filename: str, parsed: "ValidationResult") -> dict:
        """原子地创建批次及其合法 case，返回批次详情。"""

    def ping(self) -> None:
        """检查数据库是否可达；不可达时抛出异常。"""

    def has_any_batch(self) -> bool:
        """是否已经存在至少一个批次，用于启动播种判断。"""

    def get_batch(self, batch_id: str) -> dict | None:
        """返回批次详情与各状态计数；不存在时返回 None。"""

    def list_cases(
        self,
        batch_id: str,
        status: str | None,
        page: int,
        page_size: int,
    ) -> tuple[int, list[dict]] | None:
        """分页列出批次内 case；批次不存在时返回 None。"""

    def get_case(self, case_id: str) -> dict | None:
        """返回单个 case；不存在时返回 None。"""

    def get_case_with_reviews(self, case_id: str) -> dict | None:
        """返回 case 及其完整审核历史；不存在时返回 None。"""

    def apply_review(self, case_id: str, stage: int, decision: str) -> tuple[dict, dict]:
        """原子地转移审核状态并追加审核事件。

        返回更新后的 case 和本次审核事件。case 不存在时抛出 ``CaseNotFound``；
        非法转移由状态机抛出 ``InvalidTransition``。
        """

    def reset_processing(self, batch_id: str | None = None) -> int:
        """把 processing case 重置为 pending；不传 batch_id 时处理全部。"""

    def prepare_batch_processing(self, batch_id: str) -> list[dict]:
        """回收孤儿 processing，领取全部 pending case，返回待处理 case。

        批次不存在时抛出 ``BatchNotFound``。
        """

    def mark_ocr_done(
        self, case_id: str, fields: dict, attempts: int
    ) -> dict | None:
        """写入 OCR 成功字段并置为 ocr_done；case 不在 processing 时返回 None。"""

    def mark_ocr_failed(
        self, case_id: str, kind: str, reason: str, attempts: int
    ) -> dict | None:
        """写入 OCR 失败原因并置为 ocr_failed；case 不在 processing 时返回 None。"""

    def retry_ocr(self, case_id: str) -> dict:
        """把可重试的 ocr_failed case 重置为 pending。

        case 不存在抛 ``CaseNotFound``；状态或失败类型不允许时抛
        ``OcrRetryNotAllowed``。
        """

    def get_cases_by_status(self, batch_id: str, status: str) -> list[dict] | None:
        """返回批次内指定状态的全部 case；批次不存在时返回 None。"""

    def commit_export(
        self,
        batch_id: str,
        expected_case_ids: list[str],
        export: dict,
    ) -> dict:
        """原子校验并导出 case，创建 export 记录。

        批次不存在抛 ``BatchNotFound``；stage2_approved 集合与预期不一致时抛
        ``ExportConflict``。
        """

    def get_export(self, export_id: str) -> dict | None:
        """按 id 返回 export 元数据与交付信息。"""

    def update_export_delivery(
        self,
        export_id: str,
        status: str,
        attempts: int,
        receipt: dict | None,
        error: str | None,
        delivered_at: str | None,
    ) -> dict | None:
        """更新 export 的交付状态；export 不存在时返回 None。"""


def get_storage() -> Storage:
    """FastAPI 依赖：按当前环境变量创建存储实现。"""

    # 延迟导入，避免协议模块反向依赖具体实现。
    from .sqlite_storage import SqliteStorage

    return SqliteStorage.from_env()
