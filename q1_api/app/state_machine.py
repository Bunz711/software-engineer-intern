"""审核状态机。

所有合法状态、终态以及审核转移规则都集中在本模块，路由层只负责调用。
"""

from __future__ import annotations

from typing import Final

# 所有 case 状态。顺序仅用于批次计数展示，不参与转移判断。
STATUSES: Final[tuple[str, ...]] = (
    "pending",
    "processing",
    "ocr_done",
    "stage1_approved",
    "stage1_rejected",
    "stage2_approved",
    "stage2_rejected",
    "ocr_failed",
    "exported",
)

# 终结状态：一旦进入，就不能再审核或再次流转。
TERMINAL_STATUSES: Final[frozenset[str]] = frozenset(
    {"stage1_rejected", "stage2_rejected", "exported"}
)

# (当前状态, 审核阶段, 决定) -> 下一状态。
# 这是唯一的转移表；新增/修改规则只改这里。
REVIEW_TRANSITIONS: Final[dict[tuple[str, int, str], str]] = {
    ("ocr_done", 1, "approve"): "stage1_approved",
    ("ocr_done", 1, "reject"): "stage1_rejected",
    ("stage1_approved", 2, "approve"): "stage2_approved",
    ("stage1_approved", 2, "reject"): "stage2_rejected",
}


class InvalidTransition(Exception):
    """当前状态不允许所请求的审核操作。"""

    def __init__(self, message: str, *, current_status: str) -> None:
        super().__init__(message)
        self.current_status = current_status


def next_review_status(current_status: str, stage: int, decision: str) -> str:
    """返回审核后的新状态；非法转移抛出 InvalidTransition。"""

    key = (current_status, stage, decision)
    if key in REVIEW_TRANSITIONS:
        return REVIEW_TRANSITIONS[key]

    raise InvalidTransition(
        _explain_invalid_transition(current_status, stage, decision),
        current_status=current_status,
    )


def _explain_invalid_transition(current_status: str, stage: int, decision: str) -> str:
    """生成对员工可读的 409 原因。"""

    if current_status == "ocr_failed":
        return "case OCR failed; OCR must succeed before review"
    if current_status == "processing":
        return "case is currently being processed by OCR; wait for completion"
    if current_status == "stage1_rejected":
        return "case was rejected at stage 1 and is terminal"
    if current_status == "stage2_rejected":
        return "case was rejected at stage 2 and is terminal"
    if current_status == "exported":
        return "case was exported and can no longer be reviewed"

    # 未进入 stage 1 的 case 先提示缺前置阶段，比泛泛的“尚未 OCR”更有指导性。
    if stage == 2 and current_status in ("pending", "ocr_done"):
        return (
            "stage 2 review requires stage1_approved "
            f"(current status: {current_status})"
        )
    if current_status == "pending":
        return "case has not completed OCR (status: pending); OCR must succeed before review"

    if stage == 1 and current_status in ("stage1_approved", "stage2_approved"):
        return f"stage 1 has already been decided (status: {current_status})"
    if stage == 2 and current_status == "stage2_approved":
        return "stage 2 has already been decided (status: stage2_approved)"

    return (
        f"cannot apply {decision!r} at stage {stage} "
        f"when case status is {current_status!r}"
    )
