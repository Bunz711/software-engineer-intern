"""OCR 服务客户端：只负责“单次请求”及错误分类，重试由处理服务负责。"""

from __future__ import annotations

from dataclasses import dataclass

import httpx


@dataclass(frozen=True)
class OcrFields:
    """OCR 成功返回的字段。"""

    id_number: str
    full_name: str
    dob: str
    issue_date: str
    confidence: float


class OcrFailure(Exception):
    """一次 OCR 请求失败。

    ``kind`` 用于落库和员工重试判断；``retryable`` 决定服务层是否继续尝试。
    """

    def __init__(self, kind: str, reason: str, *, retryable: bool) -> None:
        super().__init__(reason)
        self.kind = kind
        self.reason = reason
        self.retryable = retryable


class OcrClient:
    """调用 mock OCR 的 `/ocr/parse`。"""

    def __init__(self, url: str, timeout_seconds: float) -> None:
        self.url = url
        self.timeout_seconds = timeout_seconds

    async def parse_once(self, case_id: str, image_ref: str) -> OcrFields:
        """执行一次 OCR 请求，不包含重试。"""

        try:
            async with httpx.AsyncClient(
                timeout=self.timeout_seconds
            ) as client:
                response = await client.post(
                    self.url,
                    json={"case_id": case_id, "image_ref": image_ref},
                )
        except httpx.TimeoutException as exc:
            raise OcrFailure(
                "timeout",
                f"OCR request timed out after {self.timeout_seconds:g}s",
                retryable=True,
            ) from exc
        except httpx.RequestError as exc:
            raise OcrFailure(
                "network",
                f"OCR request failed: {type(exc).__name__}: {exc}",
                retryable=True,
            ) from exc

        if response.status_code == 200:
            return _parse_success(response)

        reason = _error_reason(response)
        if response.status_code == 422:
            raise OcrFailure("unreadable", reason, retryable=False)
        if response.status_code == 400:
            raise OcrFailure(
                "invalid_request",
                f"OCR rejected the request: {reason}",
                retryable=False,
            )
        if response.status_code >= 500:
            raise OcrFailure(
                "transient",
                f"OCR HTTP {response.status_code}: {reason}",
                retryable=True,
            )

        raise OcrFailure(
            "invalid_request",
            f"OCR HTTP {response.status_code}: {reason}",
            retryable=False,
        )


def _parse_success(response: httpx.Response) -> OcrFields:
    try:
        payload = response.json()
    except ValueError as exc:
        raise OcrFailure(
            "internal",
            "OCR returned a non-JSON 200 response",
            retryable=False,
        ) from exc

    if not isinstance(payload, dict):
        raise OcrFailure(
            "internal",
            "OCR returned an unexpected 200 response shape",
            retryable=False,
        )

    try:
        return OcrFields(
            id_number=str(payload["id_number"]),
            full_name=str(payload["full_name"]),
            dob=str(payload["dob"]),
            issue_date=str(payload["issue_date"]),
            confidence=float(payload["confidence"]),
        )
    except (KeyError, TypeError, ValueError) as exc:
        raise OcrFailure(
            "internal",
            f"OCR response is missing required fields: {exc}",
            retryable=False,
        ) from exc


def _error_reason(response: httpx.Response) -> str:
    try:
        payload = response.json()
        if isinstance(payload, dict) and payload.get("error"):
            return str(payload["error"])
    except ValueError:
        pass
    text = response.text.strip()
    return text or f"HTTP {response.status_code}"
