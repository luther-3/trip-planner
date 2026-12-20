"""Deterministic effective projection for immutable readiness facts."""

from datetime import datetime, timezone
import json

from .ticket_policy import ticket_expiry_state


def expired_ticket_action_ids(
    actions: list[dict], evidence_by_action: dict[str, list[dict]], *, now: datetime | None = None,
) -> set[str]:
    """Identify old ticket actions whose authoritative evidence has explicitly expired."""
    actionable_types = {"ticket_purchase", "reservation", "identity_prepare"}
    return {
        action["id"]
        for action in actions
        if action.get("domain") == "ticket"
        and action.get("action_type") in actionable_types
        and ticket_expiry_state(None, evidence_by_action.get(action["id"], []), now=now) == "expired"
    }


def project_action(
    action: dict, *, events: list[dict], overrides: list[dict], stale: bool = False,
    expired: bool = False, now: datetime | None = None,
) -> dict:
    progress = "pending"
    if events:
        event = max(events, key=lambda item: item["created_at"])
        progress = {"complete": "completed", "dismiss": "dismissed", "reopen": "pending"}[event["event_type"]]
    if stale:
        progress = "stale"
    effective = dict(action)
    patch = {}
    if overrides:
        patch = json.loads(max(overrides, key=lambda item: item["created_at"])["patch_json"])
        effective["title"] = patch.get("display_title") or action["title"]
        effective["user_note"] = patch.get("user_note")
        effective["user_due_at"] = patch.get("user_due_at")
        effective["materials"] = list(action.get("materials") or []) + list(patch.get("extra_materials") or [])
    else:
        effective["materials"] = list(action.get("materials") or [])
        effective["user_note"] = None
        effective["user_due_at"] = None
    if expired:
        effective["is_expired"] = True
        effective["requires_recheck"] = True
        effective["history"] = {
            "origin": action.get("origin", "system"),
            "action_type": action.get("action_type"),
            "title": action.get("title"),
            "severity": action.get("severity"),
            "description": action.get("description"),
            "official_open_at": action.get("official_open_at"),
            "official_deadline": action.get("official_deadline"),
            "suggested_check_at": action.get("suggested_check_at"),
            "trusted_url": action.get("trusted_url"),
            "progress": progress,
        }
        # Keep immutable action history, events and user overrides, but do not
        # project ticket dates or links from expired official evidence as live.
        effective["official_open_at"] = None
        effective["official_deadline"] = None
        effective["suggested_check_at"] = None
        effective["deadline_kind"] = "none"
        effective["trusted_url"] = None
        effective["trusted_domain"] = None
        effective["description"] = (
            (effective.get("description") or "").rstrip()
            + " 原票务依据已过期，旧预约/放票时间仅供历史参考；请重新核查当前要求。"
        ).strip()
        if (
            progress == "pending"
            and action.get("origin", "system") == "system"
            and action.get("domain") == "ticket"
            and action.get("action_type") in {"ticket_purchase", "reservation", "identity_prepare"}
        ):
            effective["action_type"] = "requirement_check"
            effective["severity"] = "important"
            effective["title"] = patch.get("display_title") or f"重新核查 {action.get('target_label', '票务')} 票务要求"
    due = effective.get("official_deadline") or effective.get("suggested_check_at") or effective.get("user_due_at")
    effective["progress"] = progress
    effective["is_overdue"] = bool(due and progress == "pending" and _parse_time(due) < (now or datetime.now(timezone.utc)))
    effective["open_label"] = "官方开始时间" if effective.get("official_open_at") else None
    effective["deadline_label"] = "官方截止" if effective.get("official_deadline") else ("建议检查时间，不是官方截止" if effective.get("suggested_check_at") else None)
    effective["trusted_domain"] = _trusted_domain(effective.get("trusted_url"))
    effective["evidence"] = []
    return effective


def project_run(
    run: dict, actions: list[dict], events: list[dict], overrides: list[dict], *,
    current_version_id: str | None, expired_action_ids: set[str] | None = None,
    now: datetime | None = None,
) -> dict:
    stale = run.get("status") == "stale" or run.get("trip_version_id") != current_version_id
    by_action = {item["id"]: [] for item in actions}
    by_override = {item["id"]: [] for item in actions}
    for event in events:
        by_action.setdefault(event["action_id"], []).append(event)
    for override in overrides:
        by_override.setdefault(override["action_id"], []).append(override)
    expired_action_ids = expired_action_ids or set()
    projected = [
        project_action(
            item,
            events=by_action.get(item["id"], []),
            overrides=by_override.get(item["id"], []),
            stale=stale,
            expired=item["id"] in expired_action_ids,
            now=now,
        )
        for item in actions
    ]
    projected.sort(key=lambda item: ((0 if item["is_overdue"] else 1), (0 if item["progress"] == "pending" and item["severity"] == "blocking" else 1 if item["progress"] == "pending" and item["severity"] == "important" else 2 if item["progress"] == "pending" else 3), item.get("target_label", ""), item["id"]))
    result = dict(run)
    result["status"] = "stale" if stale else run.get("status")
    result["is_current_trip_version"] = not stale
    result["actions"] = projected
    result["producer_issues"] = result.get("producer_issues", [])
    return result


def _parse_time(value: str | datetime) -> datetime:
    if isinstance(value, datetime):
        parsed = value
    else:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _trusted_domain(url: str | None) -> str | None:
    if not url:
        return None
    from urllib.parse import urlparse
    return urlparse(url).netloc or None
