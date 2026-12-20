"""Translate confirmed/unknown ticket items into shared readiness proposals."""
from datetime import datetime, timezone
import hashlib
import json

from ...services.readiness_policy import ReadinessPolicy
from ...services.ticket_policy import ticket_expiry_state


class TicketReadinessProducer:
    name = "ticket_readiness"
    version = "1"

    def produce(self, connection, run: dict, *, lead_days: int = 7, timezone_name: str = "Asia/Shanghai", now: datetime | None = None) -> tuple[list[dict], list[dict]]:
        current = now or datetime.now(timezone.utc)
        if current.tzinfo is None or current.utcoffset() is None:
            current = current.replace(tzinfo=timezone.utc)
        current = current.astimezone(timezone.utc)
        rows = connection.execute("SELECT * FROM ticket_runs WHERE trip_id=? AND trip_version_id=? AND plan_hash=? AND status IN ('ready','partial','review_required') ORDER BY created_at DESC LIMIT 1", (run["trip_id"], run["trip_version_id"], run.get("plan_hash"))).fetchone()
        if rows is None:
            return [], []
        items = connection.execute("SELECT * FROM ticket_items WHERE run_id=? ORDER BY target_pointer,item_version DESC", (rows["id"],)).fetchall()
        proposals, issues = [], []
        latest: dict[str, object] = {}
        for item_row in items:
            item = dict(item_row)
            if item["target_pointer"] not in latest:
                latest[item["target_pointer"]] = item
        for item in latest.values():
            facts = [dict(e) for e in connection.execute("SELECT * FROM ticket_evidence WHERE item_id=? ORDER BY captured_at", (item["id"],))]
            expired = ticket_expiry_state(item.get("valid_until"), facts, now=current) == "expired"
            evidence = []
            for fact in facts:
                try: snapshot = json.loads(fact["fact_json"] or "{}")
                except json.JSONDecodeError: snapshot = {}
                evidence.append({"source_kind": "official_page" if fact["authority"] == "official" else "user" if fact["authority"] == "user_confirmed" else "knowledge_claim", "source_ref": fact["source_ref"], "authority": fact["authority"], "title": fact["title"], "excerpt": fact["excerpt"], "fact_snapshot": snapshot, "captured_at": fact["captured_at"], "valid_until": fact["valid_until"], "content_hash": fact["content_hash"]})
            base = {"domain": "ticket", "target_kind": "attraction", "target_pointer": item["target_pointer"], "target_label": item["target_label"], "target_hash": item["target_hash"], "trusted_url": item["official_url"], "materials": json.loads(item["materials_json"] or "[]"), "source_rule": "ticket_item", "source_rule_version": self.version, "evidence": evidence or [{"source_kind": "audit_booking", "source_ref": f"ticket_item:{item['id']}", "authority": "knowledge", "fact_snapshot": {"requirement": item["requirement"]}, "captured_at": item["checked_at"], "valid_until": item.get("valid_until"), "content_hash": hashlib.sha256(item["id"].encode()).hexdigest()}]}
            if expired:
                proposals.append({**base, "trusted_url": None, "materials": [], "action_type": "requirement_check", "severity": "important", "title": f"重新核查 {item['target_label']} 票务要求", "description": "原票务证据已过期；此前的预约或放票时间仅供历史参考，请重新核查当前官方要求。", "official_open_at": None, "official_deadline": None, "suggested_check_at": current.isoformat()})
                continue
            actionable = item["requirement"] in {"free_reservation", "timed_reservation", "paid_ticket"} and item["status"] == "confirmed"
            unknown = item["status"] in {"unknown", "conflict", "unavailable"} or item["requirement"] in {"unknown", "conflict"} or json.loads(item["release_rule_json"] or "{}").get("kind") in {"unknown", "daily_time_unknown_date"}
            if actionable:
                action_type = "ticket_purchase" if item["requirement"] == "paid_ticket" else "reservation"
                proposal = {**base, "action_type": action_type, "severity": "blocking", "title": ("完成 " if action_type == "reservation" else "购买 ") + item["target_label"] + (" 预约" if action_type == "reservation" else "门票"), "description": "请通过可信官方入口手动完成，系统不会自动预约、购票或支付。", "official_open_at": item["official_open_at"], "official_deadline": item["official_deadline"], "suggested_check_at": None}
                proposals.append(proposal)
            if item["real_name_status"] == "required":
                proposals.append({**base, "action_type": "identity_prepare", "severity": "blocking", "title": f"准备 {item['target_label']} 实名材料", "description": "仅准备证件类型；请在官方页面自行填写，系统不保存证件号码。", "official_open_at": None, "official_deadline": None, "suggested_check_at": item["suggested_check_at"]})
            if unknown:
                proposals.append({**base, "action_type": "requirement_check", "severity": "important", "title": f"重新核查 {item['target_label']} 票务要求", "description": "预约/放票规则尚未被明确证据确认；建议检查时间不是官方截止时间。", "official_open_at": None, "official_deadline": None, "suggested_check_at": item["suggested_check_at"]})
        return proposals, issues
