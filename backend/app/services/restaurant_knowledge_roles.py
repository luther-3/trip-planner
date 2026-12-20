"""Small, read-only food roles and exact-name source coalescing."""

import unicodedata

from .entity_resolution import normalize_name


def restaurant_role(name: str, cuisine_labels=(), poi_categories=()) -> str:
    labels = [str(value or "") for value in cuisine_labels]
    categories = [str(value or "") for value in poi_categories]
    name = unicodedata.normalize("NFKC", str(name or ""))
    if categories and all(any(tag in value for tag in ("冷饮店", "咖啡厅", "茶馆")) for value in categories):
        return "drink"
    if categories and all(any(tag in value for tag in ("糕饼店", "甜品店")) for value in categories):
        return "snack"
    meal_words = ("火锅", "饭庄", "餐厅", "餐馆", "面庄", "米线", "酸辣粉", "抄手", "烧烤", "串串", "麻辣烫", "纸包鱼", "家常菜", "江湖菜", "食堂", "小面")
    if any(word in name for word in meal_words) or any(any(word in label for word in meal_words) for label in labels):
        return "meal"
    text = " ".join([name, *labels])
    if any(word in text for word in ("饮品", "奶茶", "茶饮", "酸奶", "冷饮", "咖啡", "奶昔")):
        return "drink"
    if any(word in text for word in ("甜品", "糕点", "糕饼", "蛋糕", "麻薯", "麻花", "熨斗糕", "三角糕", "芋泥")):
        return "snack"
    if categories and any(any(tag in value for tag in ("中餐厅", "西餐厅", "快餐厅", "火锅店")) for value in categories):
        return "meal"
    return "unknown"


def coalesce_exact_knowledge(items: list[dict]) -> list[dict]:
    """Merge exact normalized names, preserving claims and separate branches.

    Similar brand spellings and different branches remain independent until
    an authoritative POI identity or a human decision establishes equality.
    """
    grouped: dict[str, dict] = {}
    for item in items:
        key = normalize_name(unicodedata.normalize("NFKC", str(item.get("display_name") or "")))
        if not key:
            continue
        if key not in grouped:
            grouped[key] = {
                **item, "claim_ids": list(item.get("claim_ids") or []),
                "source_refs": list(dict.fromkeys([*(item.get("source_refs") or []), *([item["source_ref"]] if item.get("source_ref") else [])])),
            }
            continue
        prior = grouped[key]
        prior["claim_ids"] = list(dict.fromkeys([*prior["claim_ids"], *(item.get("claim_ids") or [])]))
        prior["source_refs"] = list(dict.fromkeys([*prior["source_refs"], *(item.get("source_refs") or []), *([item["source_ref"]] if item.get("source_ref") else [])]))
        if prior.get("knowledge_discovery_only") and not item.get("knowledge_discovery_only"):
            prior["reason"] = item.get("reason") or prior.get("reason")
        prior["knowledge_discovery_only"] = bool(prior.get("knowledge_discovery_only") and item.get("knowledge_discovery_only"))
        if not prior.get("area_evidence") and item.get("area_evidence"):
            prior["area_label"] = item.get("area_label")
            prior["area_evidence"] = True
            prior["knowledge_related"] = item.get("knowledge_related", True)
    return list(grouped.values())
