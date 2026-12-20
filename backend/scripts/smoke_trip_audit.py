"""Opt-in real Amap smoke test; never prints credentials or full URLs."""

import asyncio
from pathlib import Path
import sys
import time

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.adapters.audit.amap import AmapAuditProvider
from app.config import get_settings
from app.models.schemas import Attraction, Location
from app.services.amap_service import get_amap_service


async def main() -> None:
    settings = get_settings()
    if not settings.amap_api_key:
        print("SKIP: AMAP_API_KEY 未配置")
        return
    provider = AmapAuditProvider(get_amap_service())
    attraction = Attraction(name="西湖", address="杭州市西湖区", location=Location(longitude=120.15, latitude=30.25), visit_duration=120, description="smoke")
    started = time.perf_counter()
    result = await provider.lookup_poi(attraction, "杭州")
    print({"provider": "AmapAuditProvider", "elapsed_ms": round((time.perf_counter() - started) * 1000, 1), "result_type": type(result).__name__})


if __name__ == "__main__":
    asyncio.run(main())
