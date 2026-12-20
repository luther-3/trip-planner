import pytest
from pydantic import ValidationError

from app.models.knowledge import ExtractionResponse


def valid_response() -> dict:
    return {
        "entities": [
            {
                "entity_type": "restaurant",
                "name": "知味观",
                "city": "杭州",
                "claims": [
                    {
                        "predicate": "recommended_dish",
                        "value": ["小笼包"],
                        "evidence_text": "推荐小笼包",
                        "evidence_start": 0,
                        "evidence_end": 6,
                        "fact_type": "soft",
                        "model_confidence": 0.9,
                    }
                ],
            }
        ]
    }


def test_strict_extraction_schema_accepts_whitelisted_domain() -> None:
    parsed = ExtractionResponse.model_validate(valid_response())
    assert parsed.entities[0].claims[0].predicate.value == "recommended_dish"


@pytest.mark.parametrize(
    "mutate",
    [
        lambda value: value["entities"][0].update(entity_type="hotel"),
        lambda value: value["entities"][0]["claims"][0].update(predicate="secret_score"),
        lambda value: value["entities"][0]["claims"][0].update(evidence_end=0),
        lambda value: value["entities"][0].update(unexpected=True),
    ],
)
def test_strict_extraction_schema_rejects_uncontrolled_values(mutate) -> None:
    value = valid_response()
    mutate(value)
    with pytest.raises(ValidationError):
        ExtractionResponse.model_validate(value)


def test_predicate_must_belong_to_entity_type() -> None:
    value = valid_response()
    value["entities"][0]["claims"][0]["predicate"] = "ticket_price"
    with pytest.raises(ValidationError, match="not allowed"):
        ExtractionResponse.model_validate(value)


@pytest.mark.parametrize("entity_type", ["restaurant", "attraction"])
@pytest.mark.parametrize("predicate", ["transport_suggestion", "pitfall_tip"])
def test_place_entities_accept_transport_and_pitfall_knowledge(
    entity_type: str, predicate: str
) -> None:
    value = valid_response()
    value["entities"][0]["entity_type"] = entity_type
    value["entities"][0]["claims"][0]["predicate"] = predicate

    parsed = ExtractionResponse.model_validate(value)

    assert parsed.entities[0].claims[0].predicate.value == predicate
