from app.models.schemas import Meal
from app.services.trip_public_projection import public_trip_plan, sanitize_meal_description

from test_hotel_thin_flow import _plan


def test_sanitize_existing_meal_description_keeps_user_risks_only():
    raw = (
        "重庆菜 · 解放碑 · 来源：本地知识；"
        "营业、排队、价格和预约信息需临行确认、"
        "本餐核验候选不足，跨餐次复用；同名全程最多两次；"
        "该高德POI也以其他名称候选出现，按同一店铺共享全程最多两次的复用上限；"
        "为满足最低候选数，保底类型可能重复"
    )
    assert sanitize_meal_description(raw) == (
        "重庆菜 · 解放碑 · 来源：本地知识；营业、排队、价格和预约信息需临行确认"
    )


def test_public_trip_plan_does_not_mutate_persisted_plan():
    plan = _plan()
    internal = "本地特色 · 景点附近 · 来源：模型补充；本餐核验候选不足，跨餐次复用；同名全程最多两次"
    plan = plan.model_copy(update={
        "days": [
            plan.days[0].model_copy(update={
                "meals": [Meal(type="lunch", name="测试餐厅", description=internal)],
            }),
            *plan.days[1:],
        ],
    })
    public = public_trip_plan(plan)
    assert public.days[0].meals[0].description == "本地特色 · 景点附近 · 来源：模型补充"
    assert plan.days[0].meals[0].description == internal
