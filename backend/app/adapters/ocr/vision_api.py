"""OpenAI-compatible visual OCR adapter with sanitized failures."""

import base64

import httpx

from .base import OCRInput, OCRProviderError, OCRResult


class VisionAPIProvider:
    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model_id: str,
        timeout: float,
        client: httpx.AsyncClient | None = None,
    ) -> None:
        if not model_id:
            raise ValueError("OCR_MODEL_ID must be configured")
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model_id = model_id
        self.timeout = timeout
        self._client = client

    async def recognize(self, image: OCRInput) -> OCRResult:
        encoded = base64.b64encode(image.content).decode("ascii")
        payload = {
            "model": self.model_id,
            "temperature": 0,
            "messages": [
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": "逐字转录图片中可见的文字。不要总结、改写或补充；只输出转录文本。",
                        },
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:{image.mime_type};base64,{encoded}"},
                        },
                    ],
                }
            ],
        }
        headers = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
        owned_client = self._client is None
        client = self._client or httpx.AsyncClient(timeout=self.timeout)
        try:
            response = await client.post(
                f"{self.base_url}/chat/completions", json=payload, headers=headers
            )
        except httpx.TimeoutException as exc:
            raise OCRProviderError("ocr_timeout", "OCR 服务响应超时", retryable=True) from exc
        except httpx.RequestError as exc:
            raise OCRProviderError("ocr_network_error", "OCR 服务暂时无法连接", retryable=True) from exc
        finally:
            if owned_client:
                await client.aclose()
        if response.status_code == 403:
            # OpenAI-compatible providers may use HTTP 403 both for invalid
            # credentials and for a model whose free/paid quota is exhausted.
            # Keep the response body private, but preserve the stable provider
            # error code so orchestration can safely try a distinct fallback
            # model configured on the same authenticated channel.
            try:
                error = response.json().get("error", response.json())
                provider_code = str(error.get("code") or "") if isinstance(error, dict) else ""
            except (ValueError, TypeError, AttributeError):
                provider_code = ""
            if provider_code in {"insufficient_quota", "quota_exhausted"}:
                raise OCRProviderError(
                    "ocr_quota_exhausted", "OCR 主模型额度已耗尽", retryable=False
                )
        if response.status_code in {401, 403}:
            raise OCRProviderError("ocr_auth_failed", "OCR 服务认证失败", retryable=False)
        if response.status_code == 429:
            raise OCRProviderError("ocr_rate_limited", "OCR 服务请求过于频繁", retryable=True)
        if response.status_code >= 500:
            raise OCRProviderError("ocr_provider_unavailable", "OCR 服务暂时不可用", retryable=True)
        if response.status_code >= 400:
            raise OCRProviderError("ocr_request_rejected", "OCR 服务拒绝了图片请求", retryable=False)
        try:
            response_payload = response.json()
            content = response_payload["choices"][0]["message"]["content"]
            if isinstance(content, list):
                content = "".join(
                    part.get("text", "") for part in content if isinstance(part, dict)
                )
            text = content.strip()
        except (ValueError, KeyError, IndexError, TypeError, AttributeError) as exc:
            raise OCRProviderError("ocr_response_invalid", "OCR 服务返回格式非法", retryable=False) from exc
        if not text:
            raise OCRProviderError("ocr_empty_text", "OCR 未识别出可用文字", retryable=False)
        return OCRResult(
            sequence_no=image.sequence_no,
            text=text,
            provider="openai-compatible",
            model_id=self.model_id,
            usage={key: response_payload.get("usage", {}).get(key) for key in ("prompt_tokens","completion_tokens","total_tokens")} if isinstance(response_payload.get("usage"),dict) else None,
        )
