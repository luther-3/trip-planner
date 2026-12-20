"""Readiness producer for restaurant anchor verification."""
from datetime import date, datetime, timezone
import hashlib
import json

from ...services.readiness_policy import ReadinessPolicy


class RestaurantReadinessProducer:
    name = "restaurant_readiness"
    version = "1"

    def produce(self, connection, run: dict, *, lead_days: int = 7, timezone_name: str = "Asia/Shanghai") -> tuple[list[dict], list[dict]]:
        restaurant_run = connection.execute("SELECT * FROM restaurant_runs WHERE trip_id=? AND trip_version_id=? AND status IN ('ready','partial') ORDER BY created_at DESC LIMIT 1", (run["trip_id"], run["trip_version_id"])).fetchone()
        if not restaurant_run:
            return [], []
        plan_row = connection.execute("SELECT start_date,plan_json FROM trip_versions WHERE id=?", (run["trip_version_id"],)).fetchone()
        if not plan_row:
            return [], [{"code": "trip_version_missing"}]
        plan = json.loads(plan_row["plan_json"]); proposals = []; issues = []
        anchors = connection.execute("""SELECT a.*,c.display_name,c.dynamic_status,c.reservation_status,c.property_id
            FROM restaurant_anchors a JOIN restaurant_candidates c ON c.id=a.candidate_id
            WHERE a.run_id=? ORDER BY a.slot""", (restaurant_run["id"],)).fetchall()
        for anchor in anchors:
            latest = connection.execute("SELECT event_type FROM restaurant_choice_events WHERE anchor_id=? ORDER BY created_at DESC LIMIT 1", (anchor["id"],)).fetchone()
            if latest and latest["event_type"] == "dismiss":
                continue
            evidence = []
            for row in connection.execute("SELECT * FROM restaurant_candidate_evidence WHERE candidate_id=? ORDER BY created_at", (anchor["candidate_id"],)).fetchall():
                snapshot = json.loads(row["evidence_snapshot_json"] or "{}")
                evidence.append({"source_kind": "knowledge_claim", "source_ref": row["claim_id"] or row["id"], "authority": snapshot.get("authority", "knowledge"), "title": "餐厅知识声明", "fact_snapshot": {"predicate": row["predicate"], "value": json.loads(row["value_json"])}, "captured_at": row["confirmed_at"] or row["created_at"], "valid_until": row["valid_until"], "content_hash": hashlib.sha256(row["id"].encode()).hexdigest()})
            pointer = anchor["day_pointer"] if str(anchor["day_pointer"]).startswith("/") else f"/days/{anchor['day_pointer']}"
            day_date = self._day_date(plan, anchor["day_pointer"], plan_row["start_date"])
            target_hash = hashlib.sha256(f"{restaurant_run['id']}:{anchor['id']}".encode()).hexdigest()
            required = anchor["reservation_status"] == "required"
            confirmed = anchor["dynamic_status"] in {"confirmed_open", "confirmed_closed"}
            official_evidence = any(item["authority"] in {"official", "user_confirmed"} for item in evidence)
            if required and official_evidence:
                action_type, severity = "reservation", "blocking"
                title = f"核查并预约 {anchor['display_name']}"
                description = "请打开可信入口核查预约方式并手动完成；系统不自动订位。"
            elif required or not confirmed or anchor["reservation_status"] == "unknown":
                action_type, severity = "requirement_check", "important"
                title = f"重新核查 {anchor['display_name']} 餐厅状态与预约方式"
                description = "营业或预约事实未知，请在出发前重新核查；未知不等于必须预约。"
            else:
                continue
            proposals.append({"action_key_parts": [run["trip_version_id"], "restaurant", action_type, pointer, target_hash, self.name, self.version], "domain": "restaurant", "action_type": action_type, "target_kind": "restaurant_anchor", "target_pointer": pointer, "target_label": anchor["display_name"], "target_hash": target_hash, "title": title, "description": description, "severity": severity, "official_open_at": None, "official_deadline": None, "suggested_check_at": ReadinessPolicy.suggested_check_at(target_date=day_date, trip_start_date=plan_row["start_date"], lead_days=lead_days, timezone_name=timezone_name), "trusted_url": None, "materials": [], "source_rule": self.name, "source_rule_version": self.version, "evidence": evidence or [{"source_kind": "knowledge_claim", "source_ref": anchor["candidate_id"], "authority": "knowledge", "fact_snapshot": {"dynamic_status": anchor["dynamic_status"], "reservation_status": anchor["reservation_status"]}, "captured_at": restaurant_run["created_at"], "content_hash": hashlib.sha256(anchor["candidate_id"].encode()).hexdigest()}]})
        return proposals, issues

    @staticmethod
    def _day_date(plan: dict, pointer: str, fallback: str) -> str:
        try:
            index = int(str(pointer).strip("/").split("/")[-1]) if str(pointer).strip("/").split("/")[-1].isdigit() else 0
            return plan.get("days", [])[index].get("date") or fallback
        except (IndexError, TypeError, AttributeError, ValueError):
            return fallback
