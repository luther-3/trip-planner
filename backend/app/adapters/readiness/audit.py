"""Deterministic producer translating saved Audit facts into proposals."""

from datetime import datetime, timezone
import hashlib
import json

from ...services.readiness_policy import ReadinessPolicy


class AuditReadinessProducer:
    name = "audit_readiness"
    version = "1"

    def produce(self, connection, run: dict, *, lead_days: int = 7, timezone_name: str = "Asia/Shanghai") -> tuple[list[dict], list[dict]]:
        audit_id = run.get("source_audit_run_id")
        if not audit_id:
            return [], []
        bookings = connection.execute("SELECT * FROM audit_booking_readiness WHERE audit_run_id=? ORDER BY target_pointer", (audit_id,)).fetchall()
        proposals, issues = [], []
        version = connection.execute("SELECT start_date,plan_json FROM trip_versions WHERE id=?", (run["trip_version_id"],)).fetchone()
        if not version:
            return [], [{"code": "trip_version_missing"}]
        plan = json.loads(version["plan_json"])
        for booking in bookings:
            pointer = booking["target_pointer"]
            target = self._target(plan, pointer)
            if target is None:
                issues.append({"target_pointer": pointer, "code": "target_not_found"})
                continue
            finding = connection.execute("SELECT * FROM audit_findings WHERE id=?", (booking["finding_id"],)).fetchone() if booking["finding_id"] else None
            finding_status = finding["status"] if finding else "unknown"
            evidence = []
            expired_evidence = False
            if finding:
                for item in connection.execute("SELECT * FROM audit_evidence WHERE finding_id=? AND is_stale=0 ORDER BY captured_at", (finding["id"],)).fetchall():
                    if item["valid_until"] and datetime.fromisoformat(item["valid_until"].replace("Z", "+00:00")) <= datetime.now(timezone.utc):
                        expired_evidence = True
                        continue
                    evidence.append({"source_kind": "audit_evidence", "source_ref": item["source_ref"], "authority": item["authority_level"], "title": item["title"], "excerpt": item["excerpt"], "fact_snapshot": json.loads(item["fact_json"]), "captured_at": item["captured_at"], "valid_until": item["valid_until"], "content_hash": item["content_hash"]})
            requirement = booking["requirement_status"]
            if requirement == "not_required" and finding_status == "confirmed":
                continue
            if requirement == "required" and finding_status == "confirmed" and not expired_evidence and any(item["authority"] in {"official", "user_confirmed"} for item in evidence):
                title = f"完成 {target['label']} 预约"
                action_type, severity, description = "reservation", "blocking", "请打开可信入口完成预约，再手动标记完成。"
            elif requirement in {"unknown", "unavailable"} or finding_status == "conflict" or expired_evidence or (requirement == "required" and not evidence):
                title = f"重新核查 {target['label']} 预约要求"
                action_type, severity, description = "requirement_check", "important", "预约要求尚未得到确定性证据，请重新核查；这不是“必须预约”的结论。"
            else:
                continue
            facts = [item.get("fact_snapshot", {}) for item in evidence]
            official_open = _structured_time(facts, "official_open_at")
            official_deadline = _structured_time(facts, "official_deadline")
            proposals.append({
                "action_key_parts": [run["trip_version_id"], "audit", action_type, pointer, target["hash"], "audit_booking", self.version],
                "domain": "audit", "action_type": action_type, "target_kind": "attraction", "target_pointer": pointer,
                "target_label": target["label"], "target_hash": target["hash"], "title": title, "description": description,
                "severity": severity, "official_open_at": official_open, "official_deadline": official_deadline,
                "suggested_check_at": None if official_deadline else ReadinessPolicy.suggested_check_at(target_date=target.get("date"), trip_start_date=version["start_date"], lead_days=lead_days, timezone_name=timezone_name),
                "trusted_url": booking["official_url"], "materials": [], "source_rule": "audit_booking", "source_rule_version": self.version,
                "evidence": evidence or [{"source_kind": "audit_booking", "source_ref": booking["id"], "authority": "knowledge", "fact_snapshot": {"requirement_status": requirement}, "captured_at": booking["checked_at"], "content_hash": hashlib.sha256(booking["id"].encode()).hexdigest()}],
            })
        return proposals, issues

    @staticmethod
    def _target(plan: dict, pointer: str) -> dict | None:
        parts = pointer.strip("/").split("/")
        try:
            if len(parts) != 4 or parts[0] != "days" or parts[2] != "attractions": return None
            day = plan["days"][int(parts[1])]; attraction = day["attractions"][int(parts[3])]
            return {"label": attraction["name"], "date": day.get("date"), "hash": hashlib.sha256(json.dumps(attraction, sort_keys=True, ensure_ascii=False).encode()).hexdigest()}
        except (KeyError, IndexError, TypeError, ValueError): return None


def _structured_time(facts: list[dict], key: str) -> str | None:
    for fact in facts:
        value = fact.get(key)
        if isinstance(value, str):
            try: datetime.fromisoformat(value.replace("Z", "+00:00")); return value
            except ValueError: pass
    return None
