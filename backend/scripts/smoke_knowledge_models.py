"""Minimal real-provider smoke test for knowledge extraction and visual OCR."""

import asyncio
import argparse
from io import BytesIO
from pathlib import Path
import sys
from time import perf_counter

from PIL import Image, ImageDraw, ImageFont

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.adapters.extraction.knowledge_extractor import KnowledgeExtractor
from app.adapters.extraction.openai_compatible import OpenAIExtractionModel
from app.adapters.ocr.base import OCRInput
from app.adapters.ocr.vision_api import VisionAPIProvider
from app.config import Settings
from app.services.evidence_alignment import align_evidence
from app.services.ocr_batch import OCRBatchProcessor


SOURCE_TEXT = "西湖很适合傍晚散步，但开放时间和预约要求应以官方当天公告为准。"
OCR_TEXT = "测试图片：西湖适合傍晚散步\n开放时间请以官方为准"


def make_test_image() -> bytes:
    image = Image.new("RGB", (1400, 500), "white")
    draw = ImageDraw.Draw(image)
    font_path = Path("C:/Windows/Fonts/msyh.ttc")
    if not font_path.is_file():
        raise RuntimeError("Windows 中文字体不存在，无法生成 OCR 测试图片")
    font = ImageFont.truetype(str(font_path), 64)
    draw.multiline_text((70, 100), OCR_TEXT, fill="black", font=font, spacing=36)
    stream = BytesIO()
    image.save(stream, format="PNG")
    return stream.getvalue()


async def smoke_extraction(settings: Settings) -> None:
    if not (
        settings.extraction_base_url
        and settings.extraction_api_key
        and settings.extraction_model_id
    ):
        raise RuntimeError("缺少显式 EXTRACTION_BASE_URL/API_KEY/MODEL_ID")
    model = OpenAIExtractionModel(
        base_url=settings.extraction_base_url,
        api_key=settings.extraction_api_key,
        model_id=settings.extraction_model_id,
        timeout=settings.extraction_timeout,
        max_output_tokens=settings.extraction_max_output_tokens,
        thinking_mode=settings.extraction_thinking_mode,
    )
    started = perf_counter()
    result, _ = await KnowledgeExtractor(model).extract(SOURCE_TEXT)
    elapsed = perf_counter() - started
    claim_count = 0
    relocated_count = 0
    for entity in result.entities:
        for claim in entity.claims:
            claim_count += 1
            alignment = align_evidence(
                SOURCE_TEXT,
                claim.evidence_text,
                claim.evidence_start,
                claim.evidence_end,
            )
            if alignment.status not in {"exact", "relocated"}:
                raise RuntimeError("抽取模型返回的证据无法确定性回切原文")
            if alignment.status == "relocated":
                relocated_count += 1
    if not result.entities or claim_count == 0:
        raise RuntimeError("抽取模型没有从固定文本返回任何实体或声明")
    print(
        {
            "stage": "extraction",
            "status": "passed",
            "model_id": settings.extraction_model_id,
            "elapsed_seconds": round(elapsed, 2),
            "entity_count": len(result.entities),
            "claim_count": claim_count,
            "relocated_evidence_count": relocated_count,
        }
    )


async def smoke_ocr(settings: Settings) -> None:
    if not (settings.ocr_base_url and settings.ocr_api_key and settings.ocr_model_id):
        raise RuntimeError("缺少显式 OCR_BASE_URL/API_KEY/MODEL_ID")
    image_bytes = make_test_image()
    primary = VisionAPIProvider(
        base_url=settings.ocr_base_url,
        api_key=settings.ocr_api_key,
        model_id=settings.ocr_model_id,
        timeout=settings.ocr_timeout,
    )
    fallback = None
    if settings.ocr_fallback_model_id:
        fallback = VisionAPIProvider(
            base_url=settings.ocr_base_url,
            api_key=settings.ocr_api_key,
            model_id=settings.ocr_fallback_model_id,
            timeout=settings.ocr_timeout,
        )
    started = perf_counter()
    batch = await OCRBatchProcessor(primary, fallback).recognize(
        [OCRInput(sequence_no=0, content=image_bytes, mime_type="image/png", sha256="smoke-fixture")]
    )
    result = batch.results[0]
    elapsed = perf_counter() - started
    if "西湖" not in result.text:
        raise RuntimeError("OCR 响应未识别出固定图片中的关键文字‘西湖’")
    print(
        {
            "stage": "ocr",
            "status": "passed",
            "model_id": batch.actual_model_id,
            "degraded": batch.degraded,
            "primary_error_code": batch.primary_error_code,
            "elapsed_seconds": round(elapsed, 2),
            "recognized_characters": len(result.text),
        }
    )


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--stage", choices=("all", "extraction", "ocr"), default="all")
    args = parser.parse_args()
    settings = Settings()
    if args.stage in {"all", "extraction"}:
        await smoke_extraction(settings)
    if args.stage in {"all", "ocr"}:
        await smoke_ocr(settings)


if __name__ == "__main__":
    asyncio.run(main())
