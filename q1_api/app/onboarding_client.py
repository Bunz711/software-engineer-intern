"""开户服务客户端：只负责“单次 ingestion”及错误分类，重试由导出服务负责。"""

from __future__ import annotations

import httpx


class OnboardingFailure(Exception):
    """一次开户交付请求失败。"""

    def __init__(self, kind: str, reason: str, *, retryable: bool) -> None:
        super().__init__(reason)
        self.kind = kind
        self.reason = reason
        self.retryable = retryable


class OnboardingClient:
    """调用 mock 开户服务的 `/ingest`。"""

    def __init__(self, url: str, timeout_seconds: float) -> None:
        self.url = url
        self.timeout_seconds = timeout_seconds

    async def ingest_once(
        self,
        file_name: str,
        content: bytes,
        idempotency_key: str,
    ) -> dict:
        """提交一次文件；返回服务端 receipt。"""

        headers = {
            "Idempotency-Key": idempotency_key,
            "X-File-Name": file_name,
            "Content-Type": "text/csv",
        }
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout_seconds
            ) as client:
                response = await client.post(
                    self.url, content=content, headers=headers
                )
        except httpx.TimeoutException as exc:
            raise OnboardingFailure(
                "timeout",
                f"onboarding request timed out after {self.timeout_seconds:g}s",
                retryable=True,
            ) from exc
        except httpx.RequestError as exc:
            raise OnboardingFailure(
                "network",
                f"onboarding request failed: {type(exc).__name__}: {exc}",
                retryable=True,
            ) from exc

        if response.status_code == 200:
            try:
                payload = response.json()
            except ValueError as exc:
                raise OnboardingFailure(
                    "internal",
                    "onboarding returned a non-JSON 200 response",
                    retryable=False,
                ) from exc
            if not isinstance(payload, dict):
                raise OnboardingFailure(
                    "internal",
                    "onboarding returned an unexpected 200 response shape",
                    retryable=False,
                )
            return payload

        reason = _error_reason(response)
        if response.status_code == 400:
            raise OnboardingFailure(
                "invalid_request",
                f"onboarding rejected the request: {reason}",
                retryable=False,
            )
        if response.status_code >= 500:
            raise OnboardingFailure(
                "transient",
                f"onboarding HTTP {response.status_code}: {reason}",
                retryable=True,
            )
        raise OnboardingFailure(
            "invalid_request",
            f"onboarding HTTP {response.status_code}: {reason}",
            retryable=False,
        )


def _error_reason(response: httpx.Response) -> str:
    try:
        payload = response.json()
        if isinstance(payload, dict) and payload.get("error"):
            return str(payload["error"])
    except ValueError:
        pass
    text = response.text.strip()
    return text or f"HTTP {response.status_code}"
