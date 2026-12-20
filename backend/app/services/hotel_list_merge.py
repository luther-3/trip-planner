"""Pure deterministic merge rules for immutable hotel-list observations."""

from dataclasses import dataclass
import re
from typing import Any
import unicodedata


@dataclass(frozen=True)
class MergeResult:
    candidates: tuple[dict[str, Any], ...]
    issues: tuple[dict[str, Any], ...]


def normalize_hotel_name(value: str) -> str:
    return re.sub(r"[^0-9a-z\u4e00-\u9fff]", "", value.casefold())


def merge_observations(observations: list[dict[str, Any]]) -> MergeResult:
    ordered = sorted(observations, key=lambda row: (row["asset_sequence"], row["slice_sequence"], row["card_order"], row["id"]))
    groups: list[list[dict[str, Any]]] = []
    issues: list[dict[str, Any]] = []
    for observation in ordered:
        data = observation["data"]
        normalized = normalize_hotel_name(data["hotel_name"])
        compatible_group = None
        same_name_seen = False
        for group in groups:
            first = group[0]; first_data = first["data"]
            if normalize_hotel_name(first_data["hotel_name"]) != normalized:
                continue
            same_name_seen = True
            adjacent = (
                abs(observation["asset_sequence"] - first["asset_sequence"]) <= 1
                and abs(observation["global_order"] - group[-1]["global_order"]) <= 2
            )
            signal_fields = ("visible_start_price_minor", "rating_text", "opening_signal_text")
            matching_signal = any(
                data.get(field) is not None and data.get(field) == first_data.get(field)
                for field in signal_fields
            )
            conflicts = any(
                data.get(field) is not None and first_data.get(field) is not None
                and data.get(field) != first_data.get(field)
                for field in signal_fields
            )
            overlaps = observation.get("overlap_related", False) or first.get("overlap_related", False)
            if adjacent and not conflicts and (overlaps or matching_signal):
                compatible_group = group
                break
        if compatible_group is None:
            if same_name_seen:
                issues.append({"kind": "suspected_duplicate", "target_id": observation["id"]})
            groups.append([observation])
        else:
            compatible_group.append(observation)
    candidates = []
    for index, group in enumerate(groups):
        first = group[0]; merged = dict(first["data"])
        for observation in group[1:]:
            for key, value in observation["data"].items():
                if merged.get(key) in (None, [], "") and value not in (None, [], ""):
                    merged[key] = value
        candidates.append({
            "logical_key": f"{normalize_hotel_name(merged['hotel_name'])}:{index}",
            "data": merged,
            "source_observation_ids": [row["id"] for row in group],
            "merge_reason_codes": ["normalized_name", "adjacent_overlap"] if len(group) > 1 else ["single_observation"],
            "first_seen_order": min(row["global_order"] for row in group),
            "status": "usable" if first.get("completeness") == "complete" else "issue",
        })
    return MergeResult(tuple(candidates), tuple(issues))


_THIN_BADGE = "优美会"
_THIN_BADGE_SEPARATOR = r"[\s|｜·•—–\-:：/、，,]+"
_THIN_TRUNCATION_MARKERS = ("…", "...", "⋯")
_THIN_COMPLETION_SUFFIXES = {
    "店", "酒店", "宾馆", "旅馆", "大酒店", "国际酒店", "度假酒店", "公寓酒店",
}
_THIN_IDENTITY_FIELDS = ("visible_start_price_minor", "rating_text", "review_count")
_THIN_CONFLICT_FIELDS = (*_THIN_IDENTITY_FIELDS, "opening_signal_text")


def clean_thin_hotel_name(value: str) -> str:
    """Remove only the known, standalone Meituan badge from a thin name.

    Source observations are immutable.  This cleanup only affects the thin
    candidate projection and deliberately does not remove a badge-like string
    embedded in a hotel's actual name.
    """

    name = unicodedata.normalize("NFKC", value).strip()
    leading = re.compile(rf"^{re.escape(_THIN_BADGE)}{_THIN_BADGE_SEPARATOR}")
    trailing = re.compile(rf"{_THIN_BADGE_SEPARATOR}{re.escape(_THIN_BADGE)}$")
    while True:
        cleaned = leading.sub("", name, count=1)
        cleaned = trailing.sub("", cleaned, count=1).strip()
        if cleaned == name:
            break
        name = cleaned
    return re.sub(r"\s+", " ", name).strip()


def _thin_normalized_name(value: str) -> str:
    return normalize_hotel_name(clean_thin_hotel_name(value))


def _matching_identity_signals(left: dict[str, Any], right: dict[str, Any]) -> int:
    return sum(
        left.get(field) is not None
        and right.get(field) is not None
        and left.get(field) == right.get(field)
        for field in _THIN_IDENTITY_FIELDS
    )


def _has_conflicting_signals(left: dict[str, Any], right: dict[str, Any]) -> bool:
    return any(
        left.get(field) is not None
        and right.get(field) is not None
        and left.get(field) != right.get(field)
        for field in _THIN_CONFLICT_FIELDS
    )


def _adjacent_overlapping_slices(left: dict[str, Any], right: dict[str, Any]) -> bool:
    if left.get("asset_sequence") != right.get("asset_sequence"):
        return False
    if abs(left.get("slice_sequence", 0) - right.get("slice_sequence", 0)) != 1:
        return False
    left_start, left_end = left.get("y_start"), left.get("y_end")
    right_start, right_end = right.get("y_start"), right.get("y_end")
    if all(isinstance(value, int) for value in (left_start, left_end, right_start, right_end)):
        return max(left_start, right_start) < min(left_end, right_end)
    # Older persisted rows and focused unit fixtures may not have crop bounds.
    return bool(left.get("overlap_related") and right.get("overlap_related"))


def _truncated_name_pair(
    left: dict[str, Any], right: dict[str, Any], left_name: str, right_name: str,
) -> bool:
    left_marked = str(left.get("_raw_hotel_name", left["data"].get("hotel_name", ""))).strip().endswith(_THIN_TRUNCATION_MARKERS)
    right_marked = str(right.get("_raw_hotel_name", right["data"].get("hotel_name", ""))).strip().endswith(_THIN_TRUNCATION_MARKERS)
    left_truncated = left["completeness"] in {"top_cut", "bottom_cut"} or left_marked
    right_truncated = right["completeness"] in {"top_cut", "bottom_cut"} or right_marked
    if left["completeness"] == "complete" and right_truncated:
        short_row, long_row = right, left
        short_name, long_name = right_name, left_name
    elif right["completeness"] == "complete" and left_truncated:
        short_row, long_row = left, right
        short_name, long_name = left_name, right_name
    else:
        return False

    if len(short_name) < 6 or not long_name.startswith(short_name) or short_name == long_name:
        return False
    suffix = long_name[len(short_name):]
    raw_short_name = str(short_row.get("_raw_hotel_name", short_row["data"].get("hotel_name", ""))).strip()
    explicit_marker = raw_short_name.endswith(_THIN_TRUNCATION_MARKERS)
    if suffix not in _THIN_COMPLETION_SUFFIXES and not explicit_marker:
        return False
    if not _adjacent_overlapping_slices(short_row, long_row):
        return False
    if _has_conflicting_signals(short_row["data"], long_row["data"]):
        return False
    return _matching_identity_signals(short_row["data"], long_row["data"]) >= 2


def merge_thin_observations(observations: list[dict[str, Any]]) -> MergeResult:
    """Conservative thin-flow merge with explicit badge and truncation rules.

    Legacy merge behavior remains available unchanged through
    :func:`merge_observations`.  Thin merging never uses edit distance or a
    generic prefix match: clipped names require neighboring overlapping crops,
    a complete counterpart, a narrow completion suffix (or an explicit
    ellipsis), and two matching identity signals.
    """

    ordered = sorted(
        observations,
        key=lambda row: (
            row["asset_sequence"], row["slice_sequence"], row["card_order"], row["id"],
        ),
    )
    prepared: list[dict[str, Any]] = []
    for observation in ordered:
        row = dict(observation)
        row["data"] = dict(observation["data"])
        row["_raw_hotel_name"] = str(row["data"].get("hotel_name", ""))
        row["data"]["hotel_name"] = clean_thin_hotel_name(row["_raw_hotel_name"])
        row["_normalized_hotel_name"] = _thin_normalized_name(row["_raw_hotel_name"])
        prepared.append(row)

    groups: list[list[dict[str, Any]]] = []
    issues: list[dict[str, Any]] = []
    for observation in prepared:
        normalized = observation["_normalized_hotel_name"]
        matching_name_seen = False
        compatible_group: list[dict[str, Any]] | None = None
        for group in groups:
            candidate = group[-1]
            same_name = normalized == candidate["_normalized_hotel_name"]
            same_slice = observation.get("slice_id") == candidate.get("slice_id")
            if not same_name and not _truncated_name_pair(
                observation, candidate,
                observation["_normalized_hotel_name"], candidate["_normalized_hotel_name"],
            ):
                continue
            matching_name_seen = matching_name_seen or same_name
            if (
                same_name and not same_slice
            ) or (not same_name and _truncated_name_pair(
                observation, candidate,
                observation["_normalized_hotel_name"], candidate["_normalized_hotel_name"],
            )):
                compatible_group = group
                break
        if compatible_group is None:
            if matching_name_seen:
                issues.append({"kind": "suspected_duplicate", "target_id": observation["id"]})
            groups.append([observation])
        else:
            compatible_group.append(observation)

    candidates = []
    for index, group in enumerate(groups):
        complete = next((row for row in group if row["completeness"] == "complete"), group[0])
        merged = dict(complete["data"])
        merge_reasons = ["thin_normalized_name"]
        group_names = {_thin_normalized_name(row["_raw_hotel_name"]) for row in group}
        if len(group) > 1 and len(group_names) == 1:
            merge_reasons.append("thin_exact_cross_slice_deduplicated")
            if any(
                _has_conflicting_signals(left["data"], right["data"])
                for index, left in enumerate(group)
                for right in group[index + 1:]
            ):
                issues.append({"kind": "suspected_duplicate", "target_id": group[-1]["id"]})
        elif len(group) > 1:
            merge_reasons.append("thin_verified_truncation_completion")
        if any(row["_raw_hotel_name"] != row["data"]["hotel_name"] for row in group):
            merge_reasons.append("thin_platform_badge_removed")
        for observation in group:
            for key, value in observation["data"].items():
                if merged.get(key) in (None, [], "") and value not in (None, [], ""):
                    merged[key] = value
        clean_name = clean_thin_hotel_name(str(merged.get("hotel_name", "")))
        merged["hotel_name"] = clean_name
        candidates.append({
            "logical_key": f"{_thin_normalized_name(clean_name)}:{index}",
            "data": merged,
            "source_observation_ids": [row["id"] for row in group],
            "merge_reason_codes": merge_reasons if len(group) > 1 or len(merge_reasons) > 1 else ["single_observation"],
            "first_seen_order": min(row["global_order"] for row in group),
            "status": "usable" if any(row["completeness"] == "complete" for row in group) else "issue",
        })
    return MergeResult(tuple(candidates), tuple(issues))
