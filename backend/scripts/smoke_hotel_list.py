"""Opt-in real smoke for private hotel-list screenshots; never prints content or paths."""

import asyncio
from hashlib import sha256
from pathlib import Path
import sys
from time import perf_counter

from PIL import Image

BACKEND_DIR=Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path: sys.path.insert(0,str(BACKEND_DIR))

from app.adapters.extraction.hotel_list_extractor import HotelListCardExtractor
from app.adapters.extraction.hotel_list_extractor import HotelListExtractionError
from app.adapters.extraction.openai_compatible import OpenAIExtractionModel
from app.adapters.hotel.amap import HotelAmapError, HotelAmapProvider, HotelListAmapPrescreenProvider
from app.adapters.ocr.base import OCRInput
from app.adapters.ocr.vision_api import VisionAPIProvider
from app.config import Settings
from app.models.hotels import TransportPreference
from app.models.schemas import Location
from app.services.amap_service import AmapService
from app.services.hotel_image_tiler import HotelImageTiler
from app.services.hotel_list_merge import merge_observations, normalize_hotel_name
from app.services.hotel_list_shortlist import PrescreenCandidate, build_shortlist
from app.services.ocr_batch import OCRBatchProcessor


async def main() -> int:
    settings=Settings()
    if not (settings.ocr_base_url and settings.ocr_api_key and settings.ocr_model_id and settings.extraction_base_url and settings.extraction_api_key and settings.extraction_model_id):
        print({"status":"failed","error_code":"hotel_list_model_config_missing"}); return 2
    assets=[]
    for path in settings.app_data_dir.rglob("*") if settings.app_data_dir.exists() else []:
        if path.suffix.lower() not in {".png",".jpg",".jpeg",".webp"}: continue
        try:
            with Image.open(path) as image:
                if image.size==(1080,2376): assets.append(path)
        except Exception: pass
    if len(assets)<2:
        print({"status":"failed","error_code":"hotel_list_real_assets_missing","asset_count":len(assets)}); return 2
    assets=assets[:2]; tiler=HotelImageTiler(tile_height=settings.hotel_list_tile_height_px,overlap=settings.hotel_list_tile_overlap_px,max_tiles=settings.hotel_list_max_tiles)
    primary=VisionAPIProvider(base_url=settings.ocr_base_url,api_key=settings.ocr_api_key,model_id=settings.ocr_model_id,timeout=settings.ocr_timeout)
    fallback=VisionAPIProvider(base_url=settings.ocr_base_url,api_key=settings.ocr_api_key,model_id=settings.ocr_fallback_model_id,timeout=settings.ocr_timeout) if settings.ocr_fallback_model_id else None
    model=OpenAIExtractionModel(base_url=settings.extraction_base_url,api_key=settings.extraction_api_key,model_id=settings.extraction_model_id,timeout=settings.extraction_timeout,max_output_tokens=settings.extraction_max_output_tokens,thinking_mode=settings.extraction_thinking_mode)
    extractor=HotelListCardExtractor(model); observations=[]; total_tiles=degraded=truncated=failed_tiles=0; ocr_usage={"prompt_tokens":0,"completion_tokens":0,"total_tokens":0}; started=perf_counter()
    for asset_index,path in enumerate(assets):
        tiles=tiler.tile(path.read_bytes()); total_tiles+=len(tiles)
        batch=await OCRBatchProcessor(primary,fallback).recognize([OCRInput(tile.sequence_no,tile.content,"image/png",tile.source_hash) for tile in tiles])
        for result in batch.results:
            for key in ocr_usage:
                if result.usage and isinstance(result.usage.get(key),int): ocr_usage[key]+=result.usage[key]
        degraded+=int(batch.degraded)
        for tile,result in zip(tiles,batch.results,strict=True):
            source=f"[原图 {asset_index+1} / 切片 {tile.sequence_no+1} / y={tile.y_start}..{tile.y_end}]\n{result.text}"
            try: extracted,_=await extractor.extract(source)
            except HotelListExtractionError:
                failed_tiles+=1
                continue
            for card in extracted.cards:
                truncated+=int(card.completeness.value!="complete")
                observations.append({"id":f"o{len(observations)}","data":card.model_dump(mode="json",exclude={"evidence_spans"}),"asset_sequence":asset_index,"slice_sequence":tile.sequence_no,"card_order":card.card_order,"global_order":len(observations),"overlap_related":bool(tile.overlap_top or tile.overlap_bottom),"completeness":card.completeness.value})
    merged=merge_observations(observations); resolved=[]; amap_calls=0
    match_diagnostics={"no_high_confidence":0,"ambiguous_high_confidence":0,"unique_high_confidence":0}
    if settings.amap_api_key:
        service=AmapService(api_key=settings.amap_api_key); provider=HotelAmapProvider(service)
        anchors=[Location(longitude=106.579,latitude=29.556),Location(longitude=106.551,latitude=29.565)]
        for item in merged.candidates[:10]:
            name=item["data"]["hotel_name"]
            pois=await asyncio.to_thread(service.search_poi,name,"重庆",True); amap_calls+=1
            ranked=sorted(((HotelListAmapPrescreenProvider.match_score(name,poi.name),poi) for poi in pois),key=lambda item:(-item[0],item[1].id)); qualified=[item for item in ranked if item[0]>=90]
            if not qualified: match_diagnostics["no_high_confidence"]+=1; continue
            top=[poi for score,poi in qualified if score==qualified[0][0]]
            if len(top)!=1: match_diagnostics["ambiguous_high_confidence"]+=1; continue
            match_diagnostics["unique_high_confidence"]+=1; poi=top[0]; hotel=poi.location
            entrances=await provider.nearby_metro_entrances(hotel,limit=3); amap_calls+=1
            walks=[]
            for entrance in entrances:
                walks.append(await provider.route(hotel,entrance.location,city="重庆",mode="walking")); amap_calls+=1
            metro=min((route.distance_meters for route in walks),default=None)
            total=worst=transfers=0; complete=True
            for origin,destination in ((hotel,anchors[0]),(anchors[1],hotel)):
                try: route=await provider.route(origin,destination,city="重庆",mode="public_transit"); amap_calls+=1
                except HotelAmapError as exc:
                    if exc.code!="hotel_route_unavailable": complete=False; break
                    route=await provider.route(origin,destination,city="重庆",mode="walking"); amap_calls+=1
                    if route.distance_meters>2000: complete=False; break
                total+=route.duration_seconds;worst=max(worst,route.duration_seconds);transfers+=route.transfer_count
            resolved.append(PrescreenCandidate(item["logical_key"],poi.id,TransportPreference.PUBLIC_TRANSIT,total,worst,transfers,metro,item["first_seen_order"],item["data"].get("visible_start_price_minor"),None,bool(item["data"].get("opening_signal_text")),complete))
    shortlist=build_shortlist(resolved,price_ratio=settings.hotel_list_price_signal_ratio,area_slack_ratio=settings.hotel_list_area_commute_slack_ratio)
    status="passed" if observations else "failed"
    extraction_usage={key:sum(event.get(key) or 0 for event in model.usage_events) for key in ("prompt_tokens","completion_tokens","total_tokens","cache_hit_tokens","reasoning_tokens")}
    print({"status":status,"error_code":None if observations else "hotel_list_no_usable_observations","asset_count":len(assets),"dimensions":"1080x2376","manual_visible_card_count":8,"tile_count":total_tiles,"failed_tile_count":failed_tiles,"ocr_model":settings.ocr_model_id,"ocr_degraded_asset_count":degraded,"ocr_usage":ocr_usage,"extraction_model":settings.extraction_model_id,"extraction_call_count":len(model.usage_events),"extraction_usage":extraction_usage,"observation_count":len(observations),"candidate_count":len(merged.candidates),"recall_gap_count":max(0,8-len(merged.candidates)),"suspected_duplicate_count":len(merged.issues),"truncated_or_uncertain_count":truncated,"amap_resolved_count":len(resolved),"amap_match_diagnostics":match_diagnostics,"amap_calls":amap_calls,"shortlist_count":len(shortlist),"elapsed_seconds":round(perf_counter()-started,2)})
    return 0 if observations else 1


if __name__=="__main__":
    try: raise SystemExit(asyncio.run(main()))
    except Exception as exc:
        print({"status":"failed","error_code":getattr(exc,"code","hotel_list_smoke_failed")})
        raise SystemExit(1)
