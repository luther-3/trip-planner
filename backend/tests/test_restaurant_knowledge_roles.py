from app.services.restaurant_knowledge_roles import coalesce_exact_knowledge, restaurant_role


def test_full_meal_name_is_not_rejected_by_generic_cake_or_coffee_substrings():
    assert restaurant_role("年糕火锅餐厅") == "meal"
    assert restaurant_role("咖啡西餐厅", poi_categories=["餐饮服务;西餐厅"]) == "meal"
    assert restaurant_role("李若桃", poi_categories=["餐饮服务;冷饮店"]) == "drink"
    assert restaurant_role("熨斗糕和三角糕") == "snack"
    assert restaurant_role("三样子-芋泥啵啵鲜奶麻薯") == "snack"
    assert restaurant_role("茶颜悦色", cuisine_labels=["饮品"]) == "drink"
    assert restaurant_role("好又来酸辣粉") == "meal"
    assert restaurant_role("未知店名") == "unknown"


def test_exact_aliases_coalesce_sources_but_similar_names_and_branches_do_not():
    items = [
        {"display_name": "同名店（中心店）", "claim_ids": ["a"], "source_ref": "source-a", "knowledge_discovery_only": True},
        {"display_name": "同名店(中心店)", "claim_ids": ["b"], "source_ref": "source-b", "knowledge_discovery_only": False, "reason": "原文口味评价"},
        {"display_name": "同名店(郊区店)", "claim_ids": ["c"]},
        {"display_name": "十八梯板凳面", "claim_ids": ["d"]},
        {"display_name": "十八梯邓凳面", "claim_ids": ["e"]},
    ]
    result = coalesce_exact_knowledge(items)
    assert len(result) == 4
    assert result[0]["claim_ids"] == ["a", "b"]
    assert result[0]["source_refs"] == ["source-a", "source-b"]
    assert result[0]["reason"] == "原文口味评价"
    assert result[0]["knowledge_discovery_only"] is False
