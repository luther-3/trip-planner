from app.services.hotel_list_merge import merge_observations, merge_thin_observations


def observation(id, name, *, asset=0, order=0, price=68000, overlap=True):
    return {
        "id": id, "data": {"hotel_name": name, "visible_start_price_minor": price},
        "asset_sequence": asset, "slice_sequence": order, "card_order": 0,
        "global_order": order, "overlap_related": overlap, "completeness": "complete",
    }


def test_adjacent_overlap_same_card_merges_with_all_sources() -> None:
    result = merge_observations([observation("a", "山城酒店", order=0), observation("b", "山城酒店", order=1)])
    assert len(result.candidates) == 1
    assert result.candidates[0]["source_observation_ids"] == ["a", "b"]
    assert result.issues == ()


def test_same_name_conflict_or_non_adjacent_stays_separate_and_is_flagged() -> None:
    conflict = merge_observations([observation("a", "山城酒店", price=68000), observation("b", "山城酒店", order=1, price=88000)])
    assert len(conflict.candidates) == 2 and conflict.issues[0]["kind"] == "suspected_duplicate"
    branches = merge_observations([observation("a", "全季酒店解放碑店"), observation("b", "全季酒店观音桥店", order=1)])
    assert len(branches.candidates) == 2


def test_merge_is_stable_for_same_input_order_independent() -> None:
    rows = [observation("b", "山城酒店", order=1), observation("a", "山城酒店", order=0)]
    assert merge_observations(rows) == merge_observations(list(reversed(rows)))


def thin_observation(id, name, *, slice_id, slice_no, y_start, y_end, completeness="complete", price=68000, rating="4.8分", review_count=120):
    return {
        "id": id,
        "slice_id": slice_id,
        "data": {
            "hotel_name": name,
            "visible_start_price_minor": price,
            "rating_text": rating,
            "review_count": review_count,
        },
        "asset_sequence": 0,
        "slice_sequence": slice_no,
        "card_order": 0,
        "global_order": slice_no,
        "y_start": y_start,
        "y_end": y_end,
        "overlap_related": True,
        "completeness": completeness,
    }


def test_thin_removes_only_standalone_known_platform_badge_and_keeps_observation_immutable():
    source = thin_observation(
        "a", "优美会 维也纳酒店", slice_id="slice-a", slice_no=0,
        y_start=0, y_end=1600,
    )
    result = merge_thin_observations([source])
    assert result.candidates[0]["data"]["hotel_name"] == "维也纳酒店"
    assert source["data"]["hotel_name"] == "优美会 维也纳酒店"

    actual_name = thin_observation(
        "b", "优美会酒店", slice_id="slice-b", slice_no=0,
        y_start=0, y_end=1600,
    )
    assert merge_thin_observations([actual_name]).candidates[0]["data"]["hotel_name"] == "优美会酒店"


def test_thin_deduplicates_normalized_names_across_slices_and_preserves_branch_names():
    repeated = [
        thin_observation("a", "维也纳酒店 解放碑店", slice_id="slice-a", slice_no=0, y_start=0, y_end=1600),
        thin_observation("b", "维也纳酒店（解放碑店）", slice_id="slice-b", slice_no=4, y_start=6000, y_end=7600),
    ]
    result = merge_thin_observations(repeated)
    assert len(result.candidates) == 1
    assert result.candidates[0]["source_observation_ids"] == ["a", "b"]

    branches = [
        thin_observation("c", "全季酒店重庆解放碑店", slice_id="slice-c", slice_no=0, y_start=0, y_end=1600),
        thin_observation("d", "全季酒店重庆洪崖洞店", slice_id="slice-d", slice_no=1, y_start=1280, y_end=2880),
    ]
    assert len(merge_thin_observations(branches).candidates) == 2


def test_thin_merges_only_verifiable_complete_and_truncated_card_name():
    clipped = thin_observation(
        "short", "凯里亚德酒店重庆解放碑", slice_id="slice-a", slice_no=0,
        y_start=0, y_end=1600, completeness="bottom_cut",
    )
    full = thin_observation(
        "full", "凯里亚德酒店重庆解放碑店", slice_id="slice-b", slice_no=1,
        y_start=1280, y_end=2880,
    )
    result = merge_thin_observations([clipped, full])
    assert len(result.candidates) == 1
    assert result.candidates[0]["data"]["hotel_name"] == "凯里亚德酒店重庆解放碑店"
    assert "thin_verified_truncation_completion" in result.candidates[0]["merge_reason_codes"]

    branch_ambiguity = dict(full)
    branch_ambiguity["id"] = "different-branch"
    branch_ambiguity["slice_id"] = "slice-c"
    branch_ambiguity["data"] = dict(full["data"], hotel_name="凯里亚德酒店重庆解放碑景区店")
    assert len(merge_thin_observations([clipped, branch_ambiguity]).candidates) == 2

    insufficient_identity = dict(full)
    insufficient_identity["id"] = "weak-signal"
    insufficient_identity["slice_id"] = "slice-d"
    insufficient_identity["data"] = dict(full["data"], rating_text=None, review_count=None)
    assert len(merge_thin_observations([clipped, insufficient_identity]).candidates) == 2


def test_legacy_merge_does_not_apply_thin_badge_cleanup():
    legacy = observation("legacy", "优美会 维也纳酒店")
    assert merge_observations([legacy]).candidates[0]["data"]["hotel_name"] == "优美会 维也纳酒店"
