"""Small, explicit extraction comparison with privacy-safe reporting."""

import argparse
import asyncio
from dataclasses import dataclass
import json
from pathlib import Path
import sqlite3
import sys
from time import perf_counter
from typing import Any

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.adapters.extraction.hotel_extractor import HotelExtractor
from app.adapters.extraction.knowledge_extractor import KnowledgeExtractor
from app.adapters.extraction.openai_compatible import OpenAIExtractionModel
from app.config import Settings
from app.services.evidence_alignment import align_evidence


CANDIDATES = ("qwen3.7-flash", "deepseek-v4-flash")
FIXTURE_PATH = BACKEND_DIR / "tests" / "fixtures" / "model_smoke" / "cases.json"


@dataclass(frozen=True)
class EvaluationCase:
    case_id: str
    case_type: str
    source: str
    expected: dict[str, Any]
    fake_output: dict[str, Any] | None = None


class FakeModel:
    provider = "fake"

    def __init__(self, model_id: str, output: dict[str, Any]) -> None:
        self.model_id = model_id
        self.output = output
        self.calls = 0
        self.usages: list[dict[str, int | None]] = []

    async def complete(self, _prompt: str) -> str:
        self.calls += 1
        self.usages.append(_empty_usage())
        return json.dumps(self.output, ensure_ascii=False)


class MeasuredExtractionModel(OpenAIExtractionModel):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.calls = 0
        self.usages: list[dict[str, int | None]] = []

    async def complete(self, prompt: str) -> str:
        self.calls += 1
        return await super().complete(prompt)

    def _log_usage(self, usage: object) -> None:
        self.usages.append(_sanitize_usage(usage))
        super()._log_usage(usage)


def _empty_usage() -> dict[str, int | None]:
    return {"prompt": 0, "completion": 0, "total": 0, "cache_hit": 0, "reasoning": 0}


def _sanitize_usage(usage: object) -> dict[str, int | None]:
    if not isinstance(usage, dict):
        return {key: None for key in _empty_usage()}
    details = usage.get("completion_tokens_details")
    return {
        "prompt": usage.get("prompt_tokens"),
        "completion": usage.get("completion_tokens"),
        "total": usage.get("total_tokens"),
        "cache_hit": usage.get("prompt_cache_hit_tokens"),
        "reasoning": details.get("reasoning_tokens") if isinstance(details, dict) else None,
    }


def _usage_total(rows: list[dict[str, int | None]]) -> dict[str, int | None]:
    result: dict[str, int | None] = {}
    for key in _empty_usage():
        values = [row[key] for row in rows if isinstance(row.get(key), int)]
        result[key] = sum(values) if values else None
    return result


def _nth_index(source: str, evidence: str, occurrence: int) -> int:
    start = -1
    for _ in range(occurrence + 1):
        start = source.find(evidence, start + 1)
        if start < 0:
            raise ValueError("fixture_evidence_missing")
    return start


def _hydrate_fake_output(case: EvaluationCase) -> dict[str, Any]:
    output = json.loads(json.dumps(case.fake_output, ensure_ascii=False))
    if case.case_type == "knowledge":
        for entity in output["entities"]:
            for claim in entity["claims"]:
                occurrence = claim.pop("evidence_occurrence", 0)
                start = _nth_index(case.source, claim["evidence_text"], occurrence)
                claim["evidence_start"] = start
                claim["evidence_end"] = start + len(claim["evidence_text"])
    else:
        for offer in output["offers"]:
            offer["evidence_spans"] = {
                field: {
                    "start": _nth_index(case.source, exact_text, 0),
                    "end": _nth_index(case.source, exact_text, 0) + len(exact_text),
                    "exact_text": exact_text,
                }
                for field, exact_text in offer["evidence_spans"].items()
            }
    return output


def load_fixture_cases() -> list[EvaluationCase]:
    payload = json.loads(FIXTURE_PATH.read_text(encoding="utf-8"))
    return [
        EvaluationCase(
            case_id=row["case_id"],
            case_type=row["case_type"],
            source=row["source"],
            expected=row["expected"],
            fake_output=row["fake_output"],
        )
        for row in payload
    ]


def load_private_cases(settings: Settings, *, latest: int, item_ids: list[str]) -> list[EvaluationCase]:
    database_path = settings.app_data_dir / "trip_planner.sqlite3"
    if not database_path.is_file():
        raise RuntimeError("evaluation_database_missing")
    connection = sqlite3.connect(f"file:{database_path.as_posix()}?mode=ro", uri=True)
    connection.row_factory = sqlite3.Row
    try:
        selected_ids = list(item_ids)
        if latest:
            selected_ids = [
                row[0]
                for row in connection.execute(
                    """SELECT id FROM knowledge_items
                       WHERE deleted_at IS NULL AND status IN ('published','review_required')
                       ORDER BY updated_at DESC LIMIT ?""",
                    (latest,),
                )
            ]
        cases: list[EvaluationCase] = []
        for index, item_id in enumerate(selected_ids, start=1):
            item = connection.execute(
                "SELECT input_type,original_text FROM knowledge_items WHERE id=? AND deleted_at IS NULL",
                (item_id,),
            ).fetchone()
            if item is None:
                raise RuntimeError("evaluation_knowledge_item_missing")
            if item["input_type"] == "text":
                source = item["original_text"]
            else:
                artifact = connection.execute(
                    """SELECT content_text FROM knowledge_artifacts
                       WHERE item_id=? AND kind='normalized_text'
                         AND prompt_version LIKE 'ocr-transcribe-v1%'
                       ORDER BY version DESC LIMIT 1""",
                    (item_id,),
                ).fetchone()
                source = artifact[0] if artifact else None
            if not source:
                raise RuntimeError("evaluation_knowledge_source_missing")
            cases.append(EvaluationCase(f"private-knowledge-{index}", "knowledge", source, {}))
        return cases
    finally:
        connection.close()


def _validate_knowledge(case: EvaluationCase, result: Any) -> None:
    claims = []
    for entity in result.entities:
        for claim in entity.claims:
            alignment = align_evidence(
                case.source, claim.evidence_text, claim.evidence_start, claim.evidence_end
            )
            if alignment.status not in {"exact", "relocated"}:
                raise ValueError("evaluation_evidence_invalid")
            claims.append((entity.name, claim.predicate.value, claim.value))
    if not claims:
        raise ValueError("evaluation_empty_result")
    for expected in case.expected.get("claims", []):
        target = (expected["entity_name"], expected["predicate"], expected["value"])
        if target not in claims:
            raise ValueError("evaluation_expected_value_mismatch")


def _validate_hotel(case: EvaluationCase, result: Any) -> None:
    offers = [offer.model_dump(mode="json", exclude={"evidence_spans"}) for offer in result.offers]
    if len(offers) != len(case.expected["offers"]):
        raise ValueError("evaluation_expected_offer_count_mismatch")
    for expected in case.expected["offers"]:
        if not any(all(offer.get(key) == value for key, value in expected.items()) for offer in offers):
            raise ValueError("evaluation_expected_value_mismatch")


async def evaluate_case(case: EvaluationCase, model: Any) -> dict[str, Any]:
    before_calls = model.calls
    before_usage = len(model.usages)
    started = perf_counter()
    error_code = None
    try:
        if case.case_type == "knowledge":
            result, _raw = await KnowledgeExtractor(model).extract(case.source)
            _validate_knowledge(case, result)
        else:
            result, _raw = await HotelExtractor(model).extract(case.source)
            _validate_hotel(case, result)
        status = "passed"
    except Exception as exc:
        status = "failed"
        stable_code = getattr(exc, "code", None)
        if stable_code:
            error_code = stable_code
        elif str(exc).startswith("evaluation_"):
            error_code = str(exc)
        else:
            error_code = "evaluation_case_failed"
    call_count = model.calls - before_calls
    return {
        "case_id": case.case_id,
        "case_type": case.case_type,
        "status": status,
        "error_code": error_code,
        "model_id": model.model_id,
        "repaired": call_count == 2,
        "calls": call_count,
        "elapsed_seconds": round(perf_counter() - started, 2),
        "usage": _usage_total(model.usages[before_usage:]),
    }


async def run(args: argparse.Namespace) -> int:
    settings = Settings() if args.real else None
    cases = load_fixture_cases()
    if args.real:
        assert settings is not None
        if not (
            settings.extraction_base_url
            and settings.extraction_api_key
            and settings.extraction_model_id
        ):
            print({"status": "failed", "error_code": "evaluation_config_missing"})
            return 2
        if not args.use_latest_knowledge and not args.knowledge_item_id:
            print({"status": "failed", "error_code": "evaluation_private_cases_not_selected"})
            return 2
        private_cases = load_private_cases(
            settings,
            latest=args.use_latest_knowledge,
            item_ids=args.knowledge_item_id,
        )
        if len(private_cases) != 3:
            print({"status": "failed", "error_code": "evaluation_private_case_count_invalid"})
            return 2
        cases = private_cases + cases
    if args.rerun_case:
        requested = set(args.rerun_case)
        cases = [case for case in cases if case.case_id in requested]
        if len(cases) != len(requested):
            print({"status": "failed", "error_code": "evaluation_case_id_invalid"})
            return 2

    model_pass: dict[str, bool] = {}
    for candidate in CANDIDATES:
        results = []
        real_model = None
        if args.real:
            real_model = MeasuredExtractionModel(
                base_url=settings.extraction_base_url,
                api_key=settings.extraction_api_key,
                model_id=candidate,
                timeout=settings.extraction_timeout,
                max_output_tokens=settings.extraction_max_output_tokens,
                thinking_mode=settings.extraction_thinking_mode,
            )
        for case in cases:
            model = real_model or FakeModel(candidate, _hydrate_fake_output(case))
            result = await evaluate_case(case, model)
            results.append(result)
            print(result)
        model_pass[candidate] = all(result["status"] == "passed" for result in results)

    selected = next((candidate for candidate in CANDIDATES if model_pass[candidate]), None)
    print(
        {
            "status": "passed" if selected else "failed",
            "selected_model_id": selected,
            "candidate_pass": model_pass,
            "case_count": len(cases),
        }
    )
    return 0 if selected else 1


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser()
    parser.add_argument("--real", action="store_true", help="显式启用真实 Provider 调用")
    parser.add_argument("--use-latest-knowledge", type=int, choices=(3,), default=0)
    parser.add_argument("--knowledge-item-id", action="append", default=[])
    parser.add_argument("--rerun-case", action="append", default=[])
    args = parser.parse_args(argv)
    if args.use_latest_knowledge and args.knowledge_item_id:
        parser.error("--use-latest-knowledge 与 --knowledge-item-id 不能同时使用")
    if args.knowledge_item_id and len(args.knowledge_item_id) != 3:
        parser.error("--knowledge-item-id 必须恰好提供三次")
    return args


def main(argv: list[str] | None = None) -> int:
    return asyncio.run(run(parse_args(argv)))


if __name__ == "__main__":
    raise SystemExit(main())
