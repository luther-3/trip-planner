"""Append-only human decisions and effective claim projections."""

from datetime import datetime, timezone
import json
import uuid

from ..db import Database
from ..models.knowledge import DecisionType


class RecycledKnowledgeItemError(RuntimeError):
    """The claim's source item is in the recycle bin and cannot be reviewed."""


class KnowledgeDecisionRepository:
    def __init__(self, database: Database) -> None:
        self.database = database

    def decide(
        self,
        claim_id: str,
        decision: DecisionType,
        *,
        decided_value: object | None = None,
        reason: str | None = None,
    ) -> str:
        if decision == DecisionType.EDIT and decided_value is None:
            raise ValueError("编辑决定必须提供新值")
        now = datetime.now(timezone.utc).isoformat()
        decision_id = str(uuid.uuid4())
        value_json = (
            json.dumps(decided_value, ensure_ascii=False, sort_keys=True)
            if decision == DecisionType.EDIT else None
        )
        with self.database.transaction() as connection:
            claim = connection.execute(
                """SELECT c.item_id,i.status FROM knowledge_claims c
                   JOIN knowledge_items i ON i.id=c.item_id WHERE c.id=?""",
                (claim_id,),
            ).fetchone()
            if claim is None:
                raise KeyError("claim not found")
            if claim["status"] == "recycled":
                raise RecycledKnowledgeItemError("knowledge_item_recycled")
            connection.execute(
                """INSERT INTO knowledge_decisions(
                    id, claim_id, decision, decided_value_json, reason, actor, created_at
                ) VALUES (?, ?, ?, ?, ?, 'local_operator', ?)""",
                (decision_id, claim_id, decision.value, value_json, reason, now),
            )
            pending = connection.execute(
                """SELECT 1 FROM knowledge_claims c
                   WHERE c.item_id = ? AND c.policy_status = 'review_required'
                     AND NOT EXISTS (SELECT 1 FROM knowledge_decisions d WHERE d.claim_id = c.id)
                   LIMIT 1""",
                (claim["item_id"],),
            ).fetchone()
            if pending is None:
                connection.execute(
                    "UPDATE knowledge_items SET status = 'published', updated_at = ? WHERE id = ? AND status != 'recycled'",
                    (now, claim["item_id"]),
                )
        return decision_id
