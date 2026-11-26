"""运行配置。

所有值都从环境变量读取，并且每次调用动态解析，方便本地运行、Docker Compose
和测试分别覆盖。默认值面向“不使用 Docker、在本机启动 mock 服务”的场景。
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

DEFAULT_OCR_URL = "http://localhost:9100/ocr/parse"
DEFAULT_ONBOARDING_URL = "http://localhost:9200/ingest"


@dataclass(frozen=True)
class OcrSettings:
    url: str
    timeout_seconds: float
    max_attempts: int
    backoff_base_seconds: float
    concurrency: int


@dataclass(frozen=True)
class OnboardingSettings:
    url: str
    timeout_seconds: float
    max_attempts: int
    backoff_base_seconds: float


def get_ocr_settings() -> OcrSettings:
    """读取 OCR 客户端配置。"""

    return OcrSettings(
        url=os.environ.get("OCR_URL", DEFAULT_OCR_URL),
        timeout_seconds=_positive_float("OCR_TIMEOUT_SECONDS", 5.0),
        max_attempts=_positive_int("OCR_MAX_ATTEMPTS", 3),
        backoff_base_seconds=_positive_float("OCR_BACKOFF_BASE_SECONDS", 0.5),
        concurrency=_positive_int("OCR_CONCURRENCY", 5),
    )


def get_onboarding_settings() -> OnboardingSettings:
    """读取开户交付客户端配置。"""

    return OnboardingSettings(
        url=os.environ.get("ONBOARDING_URL", DEFAULT_ONBOARDING_URL),
        timeout_seconds=_positive_float("ONBOARDING_TIMEOUT_SECONDS", 5.0),
        max_attempts=_positive_int("ONBOARDING_MAX_ATTEMPTS", 3),
        backoff_base_seconds=_positive_float(
            "ONBOARDING_BACKOFF_BASE_SECONDS", 0.5
        ),
    )


def get_export_dir() -> Path:
    """导出文件目录；默认仓库根目录的 data/exports。"""

    configured = os.environ.get("EXPORT_DIR")
    if configured:
        return Path(configured).expanduser()
    return Path(__file__).resolve().parents[2] / "data" / "exports"


def _positive_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    value = default if raw is None or raw == "" else float(raw)
    if value <= 0:
        raise ValueError(f"{name} must be greater than 0")
    return value


def _positive_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    value = default if raw is None or raw == "" else int(raw)
    if value < 1:
        raise ValueError(f"{name} must be at least 1")
    return value
