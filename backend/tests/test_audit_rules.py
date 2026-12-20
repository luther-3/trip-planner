from app.services.audit_rules import evaluate_load, evaluate_walk_threshold, normalize_transport


def test_transport_normalization_is_conservative():
    assert normalize_transport("公共交通（地铁）") == "transit"
    assert normalize_transport("自驾") == "driving"
    assert normalize_transport("骑共享单车") == "unknown"


def test_walk_and_load_boundaries():
    assert evaluate_walk_threshold(2000).status == "confirmed"
    assert evaluate_walk_threshold(2001).status == "risk"
    assert evaluate_load(480, 0).severity == "info"
    assert evaluate_load(481, 0).severity == "warning"
    assert evaluate_load(660, 1).severity == "blocking"
