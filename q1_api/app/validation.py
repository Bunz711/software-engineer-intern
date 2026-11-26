"""CSV 导入校验。

导入策略：逐行校验，合法行进入批次，非法行不创建 case，但必须给出行号与原因。
``badscan`` 只是 OCR 阶段的不可读图片，不是 CSV 校验错误，因此这里不拦截。

结构规则：
- 表头缺失或重复列 -> 整个文件 400。
- 完全空白的行跳过，不计入 total/rejected。
- 列数多于表头 -> 该行拒绝。
- 只有表头 -> 合法空批次。
"""

from __future__ import annotations

import csv
import io
import re
from dataclasses import dataclass, field
from datetime import date, datetime, timezone

REQUIRED_COLUMNS: tuple[str, ...] = (
    "case_ref",
    "applicant_name",
    "id_number",
    "dob",
    "issue_date",
    "image_ref",
)

ID_PREFIX = "TEST-ID-"
_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")


class CsvImportError(ValueError):
    """整个文件无法解析（编码、表头、CSV 结构错误）。"""


@dataclass(frozen=True)
class ValidRow:
    """通过校验、可以创建 case 的一行。"""

    row_number: int
    case_ref: str
    applicant_name: str
    id_number: str
    dob: str
    issue_date: str
    image_ref: str


@dataclass(frozen=True)
class RejectedRow:
    """被拒绝的一行，必须带行号和原因。"""

    row: int
    case_ref: str | None
    reason: str


@dataclass
class ValidationResult:
    """一次导入的完整结果。"""

    rows: list[ValidRow] = field(default_factory=list)
    rejected: list[RejectedRow] = field(default_factory=list)
    total_rows: int = 0


def parse_csv(raw: bytes) -> ValidationResult:
    """解析并校验 CSV 字节内容。

    行级错误收集进 ``ValidationResult.rejected``；
    文件级错误抛出 ``CsvImportError``，由路由层转换为 400。
    """

    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise CsvImportError("file must be UTF-8 encoded text") from exc

    if not text.strip():
        raise CsvImportError("CSV file is empty")

    reader = csv.reader(io.StringIO(text, newline=""))
    try:
        header = next(reader)
    except StopIteration:
        raise CsvImportError("CSV file is empty") from None

    header = [column.strip() for column in header]
    if not header or all(not column for column in header):
        raise CsvImportError("CSV header row is empty")

    duplicates = _duplicates(header)
    if duplicates:
        raise CsvImportError(
            "duplicate column(s) in header: " + ", ".join(duplicates)
        )

    missing = [column for column in REQUIRED_COLUMNS if column not in header]
    if missing:
        raise CsvImportError(
            "missing required column(s): " + ", ".join(missing)
        )

    column_index = {name: index for index, name in enumerate(header)}
    result = ValidationResult()
    first_accepted_row: dict[str, int] = {}
    today = datetime.now(timezone.utc).date()

    try:
        for values in reader:
            # 空行不是申请数据，直接跳过，也不计入统计。
            if not values or not any(value.strip() for value in values):
                continue

            result.total_rows += 1
            line_number = reader.line_num

            if len(values) > len(header):
                result.rejected.append(
                    RejectedRow(
                        row=line_number,
                        case_ref=_value_at(values, column_index["case_ref"]),
                        reason=(
                            f"row has {len(values)} columns; "
                            f"expected at most {len(header)}"
                        ),
                    )
                )
                continue

            fields = {
                name: _value_at(values, index) for name, index in column_index.items()
            }
            case_ref = fields.get("case_ref", "")
            reasons: list[str] = []

            for column in REQUIRED_COLUMNS:
                if not fields.get(column, ""):
                    reasons.append(f"{column} is required")

            id_number = fields.get("id_number", "")
            if id_number and not id_number.startswith(ID_PREFIX):
                reasons.append(f"id_number must start with {ID_PREFIX!r}")

            parsed_dates: dict[str, date] = {}
            for date_column in ("dob", "issue_date"):
                value = fields.get(date_column, "")
                if not value:
                    continue
                parsed, problem = _parse_date(date_column, value)
                if problem:
                    reasons.append(problem)
                elif parsed is not None:
                    parsed_dates[date_column] = parsed
                    if parsed > today:
                        reasons.append(f"{date_column} must not be in the future")

            dob = parsed_dates.get("dob")
            issue_date = parsed_dates.get("issue_date")
            if dob is not None and issue_date is not None and issue_date < dob:
                reasons.append("issue_date must not be earlier than dob")

            if case_ref and case_ref in first_accepted_row:
                reasons.append(
                    f"duplicate case_ref {case_ref!r} "
                    f"(first accepted at row {first_accepted_row[case_ref]})"
                )

            if reasons:
                result.rejected.append(
                    RejectedRow(
                        row=line_number,
                        case_ref=case_ref or None,
                        reason="; ".join(reasons),
                    )
                )
                continue

            first_accepted_row[case_ref] = line_number
            result.rows.append(
                ValidRow(
                    row_number=line_number,
                    case_ref=case_ref,
                    applicant_name=fields["applicant_name"],
                    id_number=id_number,
                    dob=fields["dob"],
                    issue_date=fields["issue_date"],
                    image_ref=fields["image_ref"],
                )
            )
    except csv.Error as exc:
        raise CsvImportError(
            f"malformed CSV near line {reader.line_num}: {exc}"
        ) from exc

    return result


def _value_at(values: list[str], index: int) -> str:
    if index >= len(values):
        return ""
    return values[index].strip()


def _parse_date(column: str, value: str) -> tuple[date | None, str | None]:
    """严格解析 YYYY-MM-DD；返回 (日期, 错误原因)。"""

    if not _DATE_RE.fullmatch(value):
        return None, f"{column} must use YYYY-MM-DD format (got {value!r})"
    try:
        return date.fromisoformat(value), None
    except ValueError:
        return None, f"{column} is not a valid calendar date (got {value!r})"


def _duplicates(values: list[str]) -> list[str]:
    seen: set[str] = set()
    duplicates: set[str] = set()
    for value in values:
        if value in seen:
            duplicates.add(value)
        seen.add(value)
    return sorted(duplicates)
