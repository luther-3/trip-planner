"""Strict JSON extraction with at most one format-repair attempt."""

import json
from typing import Protocol

from pydantic import ValidationError

from ...models.knowledge import ALLOWED_PREDICATES, ExtractionResponse, KnowledgePredicate


class ExtractionModel(Protocol):
    model_id: str
    provider: str

    async def complete(self, prompt: str) -> str: ...


class ExtractionError(RuntimeError):
    def __init__(self, code: str, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable


class KnowledgeExtractor:
    prompt_version = "knowledge-extraction-v3"

    # Keep the source-semantics guard in both the initial and repair prompts.
    # It prevents a restaurant guide's location references from being
    # mistaken for attraction recommendations before the stricter planning
    # entity gate runs.
    _ATTRACTION_SOURCE_RULE = (
        "餐厅攻略中的地点若仅作为餐厅定位、路线参照或条件从句出现（例如“如果去X”或“先逛X再去饭店”），"
        "不得据此创建 attraction 实体；只有 SOURCE 明确推荐游览、打卡或体验该地点时，才可创建 attraction 实体，"
        "并使用 recommendation_reason。不要把地点名、地址或交通参照当作景点推荐。"
    )

    def __init__(self, model: ExtractionModel) -> None:
        self.model = model

    async def extract(self, source_text: str) -> tuple[ExtractionResponse, str]:
        if not source_text.strip():
            raise ExtractionError("source_text_empty", "资料正文为空")
        first = await self.model.complete(self._prompt(source_text))
        try:
            return self._parse(first), first
        except (json.JSONDecodeError, ValidationError, TypeError) as first_error:
            repair = await self.model.complete(self._repair_prompt(source_text, first, first_error))
            try:
                return self._parse(repair), repair
            except (json.JSONDecodeError, ValidationError, TypeError) as exc:
                raise ExtractionError("extraction_schema_invalid", "模型抽取结果不符合数据契约") from exc

    @staticmethod
    def _parse(raw: str) -> ExtractionResponse:
        return ExtractionResponse.model_validate(json.loads(raw))

    def _prompt(self, source_text: str) -> str:
        schema = json.dumps(ExtractionResponse.model_json_schema(), ensure_ascii=False)
        predicates = ", ".join(predicate.value for predicate in KnowledgePredicate)
        predicate_matrix = self._predicate_matrix()
        return (
            "从 SOURCE 中抽取餐厅、景点和行程建议。只输出符合 JSON_SCHEMA 的 JSON；"
            "每条声明必须带 SOURCE 中逐字存在的最短证据及字符起止位置。不得推断。\n"
            f"景点实体判定规则：{self._ATTRACTION_SOURCE_RULE}\n"
            f"predicate 只能逐字选自 PREDICATE_ENUM，禁止使用 description 等自造值。\n"
            f"PREDICATE_ENUM:\n{predicates}\n"
            f"ENTITY_PREDICATES:\n{predicate_matrix}\n"
            "合法软信息示例：{\"predicate\":\"recommendation_reason\",\"value\":\"适合散步\"}。\n"
            f"JSON_SCHEMA:\n{schema}\nSOURCE:\n{source_text}"
        )

    @staticmethod
    def _repair_prompt(source_text: str, raw: str, error: Exception) -> str:
        schema = json.dumps(ExtractionResponse.model_json_schema(), ensure_ascii=False)
        predicates = ", ".join(predicate.value for predicate in KnowledgePredicate)
        predicate_matrix = KnowledgeExtractor._predicate_matrix()
        return (
            "仅修复 JSON 或 Schema 格式，不得增加 SOURCE 中不存在的实体、声明或证据。"
            "只输出修复后的 JSON。predicate 必须逐字选自 PREDICATE_ENUM；"
            "description 不是合法谓词，描述推荐理由时使用 recommendation_reason。\n"
            f"景点实体判定规则：{KnowledgeExtractor._ATTRACTION_SOURCE_RULE}\n"
            f"PREDICATE_ENUM:\n{predicates}\nENTITY_PREDICATES:\n{predicate_matrix}\n"
            f"JSON_SCHEMA:\n{schema}\n"
            f"VALIDATION_ERROR:\n{str(error)[:1000]}\nBROKEN_OUTPUT:\n{raw[:20000]}\n"
            f"SOURCE:\n{source_text}"
        )

    @staticmethod
    def _predicate_matrix() -> str:
        return json.dumps(
            {
                entity_type.value: sorted(predicate.value for predicate in allowed)
                for entity_type, allowed in ALLOWED_PREDICATES.items()
            },
            ensure_ascii=False,
            sort_keys=True,
        )
