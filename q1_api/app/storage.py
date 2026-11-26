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


class ReviewConflict(Exception):
    """读取状态后、更新前状态被其他请求改变。"""


class Storage(Protocol):
    """批次、case 与审核事件的持久化接口。"""

    def init(self) -> None:
        """创建或迁移存储结构。"""

    def create_batch(self, source_filename: str, parsed: "ValidationResult") -> dict:
        """原子地创建批次及其合法 case，返回批次详情。"""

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


def get_storage() -> Storage:
    """FastAPI 依赖：按当前环境变量创建存储实现。"""

    # 延迟导入，避免协议模块反向依赖具体实现。
    from .sqlite_storage import SqliteStorage

    return SqliteStorage.from_env()
