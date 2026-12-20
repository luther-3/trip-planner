"""OpenAI-compatible text completion adapter for strict extraction."""

import logging
import httpx

from .knowledge_extractor import ExtractionError


logger = logging.getLogger(__name__)


class OpenAIExtractionModel:
    provider = "openai-compatible"

    def __init__(
        self,
        *,
        base_url: str,
        api_key: str,
        model_id: str,
        timeout: float,
        max_output_tokens: int = 16384,
        thinking_mode: str = "disabled",
        client: httpx.AsyncClient | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.model_id = model_id
        self.timeout = timeout
        self.max_output_tokens = max_output_tokens
        self.thinking_mode = thinking_mode
        self._client = client
        self.usage_events: list[dict[str, int | None]] = []

    async def complete(self, prompt: str) -> str:
        owned = self._client is None
        client = self._client or httpx.AsyncClient(timeout=self.timeout)
        try:
            payload = {
                "model": self.model_id,
                "temperature": 0,
                "max_tokens": self.max_output_tokens,
                "response_format": {"type": "json_object"},
                "messages": [{"role": "user", "content": prompt}],
            }
            if self.thinking_mode != "omit":
                payload["thinking"] = {"type": self.thinking_mode}
            response = await client.post(
                f"{self.base_url}/chat/completions",
                headers={"Authorization": f"Bearer {self.api_key}"},
                json=payload,
            )
        except httpx.TimeoutException as exc:
            raise ExtractionError("extraction_timeout", "知识抽取服务响应超时", retryable=True) from exc
        except httpx.RequestError as exc:
            raise ExtractionError("extraction_network_error", "知识抽取服务暂时无法连接", retryable=True) from exc
        finally:
            if owned:
                await client.aclose()
        if response.status_code in {401, 403}:
            raise ExtractionError("extraction_auth_failed", "知识抽取服务认证失败")
        if response.status_code == 429 or response.status_code >= 500:
            raise ExtractionError("extraction_provider_unavailable", "知识抽取服务暂时不可用", retryable=True)
        if response.status_code >= 400:
            raise ExtractionError("extraction_request_rejected", "知识抽取服务拒绝了请求")
        try:
            response_payload = response.json()
            content = response_payload["choices"][0]["message"]["content"]
        except (ValueError, KeyError, IndexError, TypeError) as exc:
            raise ExtractionError("extraction_response_invalid", "知识抽取服务返回格式非法") from exc
        self._log_usage(response_payload.get("usage"))
        if not isinstance(content, str) or not content.strip():
            raise ExtractionError("extraction_response_empty", "知识抽取服务返回空结果")
        return content

    def _log_usage(self, usage: object) -> None:
        if not isinstance(usage, dict):
            return
        completion_details = usage.get("completion_tokens_details")
        reasoning_tokens = (
            completion_details.get("reasoning_tokens")
            if isinstance(completion_details, dict)
            else None
        )
        self.usage_events.append({
            "prompt_tokens": usage.get("prompt_tokens"),
            "completion_tokens": usage.get("completion_tokens"),
            "total_tokens": usage.get("total_tokens"),
            "cache_hit_tokens": usage.get("prompt_cache_hit_tokens"),
            "reasoning_tokens": reasoning_tokens,
        })
        logger.info(
            "structured_extraction_usage model=%s prompt_tokens=%s completion_tokens=%s "
            "total_tokens=%s cache_hit_tokens=%s cache_miss_tokens=%s reasoning_tokens=%s",
            self.model_id,
            usage.get("prompt_tokens"),
            usage.get("completion_tokens"),
            usage.get("total_tokens"),
            usage.get("prompt_cache_hit_tokens"),
            usage.get("prompt_cache_miss_tokens"),
            reasoning_tokens,
        )
