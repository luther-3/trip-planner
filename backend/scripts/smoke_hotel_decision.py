"""Opt-in hotel smoke using fixed public fixtures; never prints keys, URLs, or raw model output."""

import argparse
import asyncio
from io import BytesIO
from pathlib import Path
import sys
from time import perf_counter

from PIL import Image, ImageDraw, ImageFont

BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.adapters.extraction.hotel_extractor import HotelExtractor
from app.adapters.extraction.openai_compatible import OpenAIExtractionModel
from app.adapters.hotel.amap import HotelAmapError, HotelAmapProvider
from app.adapters.ocr.base import OCRInput
from app.adapters.ocr.vision_api import VisionAPIProvider
from app.config import Settings
from app.models.schemas import Location
from app.services.amap_service import AmapService
from app.services.ocr_batch import OCRBatchProcessor


OTA_TEXT = (
    "携程测试样本：杭州西湖测试酒店，2026年9月1日至9月3日，1间房2位成人，"
    "全程含税价1200元，当前可订。此文本仅用于无个人信息冒烟测试。"
)
OTA_IMAGE_TEXT = "杭州西湖测试酒店\n2026年9月1日至9月3日\n1间房2位成人\n全程含税价1200元 当前可订"


def make_ota_image() -> bytes:
    image = Image.new("RGB", (1600, 600), "white")
    font_path = Path("C:/Windows/Fonts/msyh.ttc")
    if not font_path.is_file():
        raise RuntimeError("Windows 中文字体不存在")
    ImageDraw.Draw(image).multiline_text(
        (60, 60), OTA_IMAGE_TEXT, fill="black",
        font=ImageFont.truetype(str(font_path), 52), spacing=26
    )
    stream = BytesIO()
    image.save(stream, format="PNG")
    return stream.getvalue()


async def smoke_amap(settings: Settings) -> None:
    if not settings.amap_api_key:
        raise RuntimeError("缺少 AMAP_API_KEY")
    provider = HotelAmapProvider(AmapService(api_key=settings.amap_api_key))
    hotel = Location(longitude=120.1551, latitude=30.2741)
    anchors = [
        Location(longitude=120.1487, latitude=30.2420),
        Location(longitude=120.1022, latitude=30.2407),
    ]
    calls = 0
    started = perf_counter()
    entrances = await provider.nearby_metro_entrances(hotel, radius_meters=3000, limit=3)
    calls += 1
    if not entrances:
        raise RuntimeError("固定酒店点附近未返回明确地铁入口")
    walking_results = await asyncio.gather(*[
        provider.route(hotel, entrance.location, city="杭州", mode="walking")
        for entrance in entrances
    ])
    calls += len(entrances)
    walking = [
        (route.distance_meters, entrance.poi_id)
        for route, entrance in zip(walking_results, entrances)
    ]
    async def transit_or_rescue_route(origin, destination):
        try:
            return await provider.route(
                origin, destination, city="杭州", mode="transit"
            )
        except HotelAmapError as exc:
            if exc.code != "hotel_route_unavailable":
                raise
            route = await provider.route(
                origin, destination, city="杭州", mode="walking"
            )
            if route.distance_meters <= settings.audit_walk_max_meters:
                return route
            return await provider.route(
                origin, destination, city="杭州", mode="driving"
            )

    route_requests = []
    for anchor in anchors:
        for origin, destination in ((hotel, anchor), (anchor, hotel)):
            route_requests.append(transit_or_rescue_route(origin, destination))
            route_requests.append(provider.route(origin, destination, city="杭州", mode="driving"))
    results = await asyncio.gather(*route_requests)
    calls += len(results)
    transit_count = sum(result.mode == "transit" for result in results)
    walking_fallback_count = sum(result.mode == "walking" for result in results)
    driving_count = sum(result.mode == "driving" for result in results)
    print(
        {
            "stage": "amap",
            "status": "passed",
            "provider": "Amap",
            "elapsed_seconds": round(perf_counter() - started, 2),
            "external_calls": calls,
            "metro_entrance_count": len(entrances),
            "nearest_metro_walk_meters": min(walking)[0],
            "transit_route_count": transit_count,
            "walking_fallback_count": walking_fallback_count,
            "driving_route_count": driving_count,
        }
    )


def extraction_model(settings: Settings) -> OpenAIExtractionModel:
    if not (
        settings.extraction_base_url
        and settings.extraction_api_key
        and settings.extraction_model_id
    ):
        raise RuntimeError("缺少显式酒店 EXTRACTION_BASE_URL/API_KEY/MODEL_ID")
    return OpenAIExtractionModel(
        base_url=settings.extraction_base_url,
        api_key=settings.extraction_api_key,
        model_id=settings.extraction_model_id,
        timeout=settings.extraction_timeout,
        max_output_tokens=settings.extraction_max_output_tokens,
        thinking_mode=settings.extraction_thinking_mode,
    )


async def smoke_extraction(settings: Settings) -> None:
    model = extraction_model(settings)
    started = perf_counter()
    result, _raw = await HotelExtractor(model).extract(OTA_TEXT)
    if not result.offers:
        raise RuntimeError("固定 OTA 文字未抽取出报价")
    print(
        {
            "stage": "hotel_extraction",
            "status": "passed",
            "provider": model.provider,
            "model_id": model.model_id,
            "elapsed_seconds": round(perf_counter() - started, 2),
            "offer_count": len(result.offers),
        }
    )


async def smoke_ocr(settings: Settings) -> None:
    if not (settings.ocr_base_url and settings.ocr_api_key and settings.ocr_model_id):
        raise RuntimeError("缺少显式 OCR_BASE_URL/API_KEY/MODEL_ID")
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
        [OCRInput(0, make_ota_image(), "image/png", "hotel-smoke-fixture")]
    )
    result = batch.results[0]
    if "杭州" not in result.text or "1200" not in result.text:
        raise RuntimeError("OCR 未识别固定样本中的关键字段")
    print(
        {
            "stage": "hotel_ocr",
            "status": "passed",
            "provider": result.provider,
            "model_id": result.model_id,
            "degraded": batch.degraded,
            "primary_error_code": batch.primary_error_code,
            "elapsed_seconds": round(perf_counter() - started, 2),
            "recognized_characters": len(result.text),
        }
    )


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--stage", choices=("all", "amap", "extraction", "ocr"), default="all")
    args = parser.parse_args()
    settings = Settings()
    stages = []
    if args.stage in {"all", "amap"}:
        stages.append(("amap", smoke_amap))
    if args.stage in {"all", "extraction"}:
        stages.append(("hotel_extraction", smoke_extraction))
    if args.stage in {"all", "ocr"}:
        stages.append(("hotel_ocr", smoke_ocr))
    failed = False
    for name, operation in stages:
        try:
            await operation(settings)
        except Exception as exc:
            failed = True
            print(
                {
                    "stage": name,
                    "status": "failed",
                    "error_class": type(exc).__name__,
                    "error_code": getattr(exc, "code", "smoke_stage_failed"),
                }
            )
    if failed:
        raise SystemExit(1)


if __name__ == "__main__":
    asyncio.run(main())
