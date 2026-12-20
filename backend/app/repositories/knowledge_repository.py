"""Atomic persistence of versioned extraction artifacts and traceable claims."""

from datetime import datetime, timezone
from hashlib import sha256
import json
import sqlite3
import uuid

from ..adapters.extraction.knowledge_extractor import ExtractionModel
from ..db import Database
from ..models.knowledge import ExtractionResponse, PolicyStatus
from .knowledge_job_repository import KnowledgeJob, is_current_knowledge_job
from ..services.entity_resolution import EntityResolver
from ..services.publication_policy import PublicationDecision, PublicationInput, decide_publication
from ..services.evidence_alignment import align_evidence


class KnowledgeRepository:
    def __init__(self, database: Database) -> None:
        self.database = database
        self.entity_resolver = EntityResolver(database)

    def source_text(self, item_id: str) -> tuple[str, str]:
        with self.database.connect() as connection:
            item = connection.execute(
                "SELECT input_type, original_text FROM knowledge_items WHERE id = ?", (item_id,)
            ).fetchone()
            if item is None:
                raise KeyError("knowledge item not found")
            if item["input_type"] == "text":
                return item["original_text"], "original_text"
            row = connection.execute(
                """SELECT content_text, prompt_version FROM knowledge_artifacts
                   WHERE item_id = ? AND kind = 'normalized_text'
                     AND prompt_version LIKE 'ocr-transcribe-v1%'
                   ORDER BY version DESC LIMIT 1""",
                (item_id,),
            ).fetchone()
        if row is None:
            raise ValueError("normalized OCR text is unavailable")
        source_kind = "ocr_fallback" if row["prompt_version"].endswith(":fallback") else "ocr_text"
        return row["content_text"], source_kind

    def persist_extraction(
        self,
        item_id: str,
        source_text: str,
        extraction: ExtractionResponse,
        raw_output: str,
        model: ExtractionModel,
        prompt_version: str,
        forced_review_reason: str | None = None,
        job: KnowledgeJob | None = None,
    ) -> list[str] | None:
        now = datetime.now(timezone.utc).isoformat()
        input_hash = sha256(source_text.encode("utf-8")).hexdigest()
        resolutions = [
            self.entity_resolver.resolve(entity.entity_type, entity.name, entity.city)
            for entity in extraction.entities
        ]
        with self.database.transaction() as connection:
            item = connection.execute(
                "SELECT status FROM knowledge_items WHERE id=?", (item_id,)
            ).fetchone()
            if item is None or item["status"] == "recycled":
                return None
            if job is not None and (
                job.item_id != item_id or not is_current_knowledge_job(connection, job)
            ):
                return None
            normalized_artifact_id = self._ensure_normalized_artifact(
                connection, item_id, source_text, input_hash, now
            )
            extraction_artifact_id = str(uuid.uuid4())
            extraction_version = self._next_artifact_version(
                connection, item_id, None, "extraction_json"
            )
            connection.execute(
                """INSERT INTO knowledge_artifacts(
                    id, item_id, asset_id, kind, content_text, provider, model_id,
                    prompt_version, input_hash, version, created_at
                ) VALUES (?, ?, NULL, 'extraction_json', ?, ?, ?, ?, ?, ?, ?)""",
                (
                    extraction_artifact_id, item_id, raw_output, model.provider, model.model_id,
                    prompt_version, input_hash, extraction_version, now,
                ),
            )
            claim_ids: list[str] = []
            for entity, resolution in zip(extraction.entities, resolutions):
                entity_id = resolution.entity_id or str(uuid.uuid4())
                if resolution.entity_id is None:
                    connection.execute(
                        """INSERT INTO knowledge_entities(
                            id, entity_type, canonical_name, normalized_name, city, status,
                            created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            entity_id, entity.entity_type.value, entity.name,
                            resolution.normalized_name, entity.city,
                            "active" if resolution.deterministic else "needs_review", now, now,
                        ),
                    )
                for claim in entity.claims:
                    alignment = align_evidence(
                        source_text,
                        claim.evidence_text,
                        claim.evidence_start,
                        claim.evidence_end,
                    )
                    evidence_valid = alignment.status in {"exact", "relocated"}
                    value_json = json.dumps(claim.value, ensure_ascii=False, sort_keys=True)
                    conflict = connection.execute(
                        """SELECT 1 FROM knowledge_claims c
                           WHERE c.entity_id = ? AND c.predicate = ?
                             AND (
                               (c.policy_status = 'published' AND COALESCE(
                                 (SELECT d.decision FROM knowledge_decisions d
                                  WHERE d.claim_id = c.id ORDER BY d.created_at DESC LIMIT 1),
                                 'accept'
                               ) != 'reject')
                               OR COALESCE(
                                 (SELECT d.decision FROM knowledge_decisions d
                                  WHERE d.claim_id = c.id ORDER BY d.created_at DESC LIMIT 1),
                                 ''
                               ) IN ('accept', 'edit')
                             )
                             AND COALESCE(
                               (SELECT d.decided_value_json FROM knowledge_decisions d
                                WHERE d.claim_id = c.id AND d.decision = 'edit'
                                ORDER BY d.created_at DESC LIMIT 1),
                               c.value_json
                             ) != ? LIMIT 1""",
                        (entity_id, claim.predicate.value, value_json),
                    ).fetchone() is not None
                    decision = decide_publication(
                        PublicationInput(
                            evidence_valid=evidence_valid,
                            entity_deterministic=resolution.deterministic,
                            fact_type=claim.fact_type,
                            has_conflict=conflict,
                            model_confidence=claim.model_confidence,
                        )
                    )
                    if forced_review_reason is not None:
                        decision = PublicationDecision(
                            PolicyStatus.REVIEW_REQUIRED, forced_review_reason
                        )
                    claim_id = str(uuid.uuid4())
                    claim_ids.append(claim_id)
                    connection.execute(
                        """INSERT INTO knowledge_claims(
                            id, entity_id, item_id, artifact_id, predicate, value_json,
                            evidence_text, evidence_start, evidence_end, fact_type,
                            model_confidence, policy_status, review_reason, machine_version, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                        (
                            claim_id, entity_id, item_id, normalized_artifact_id,
                            claim.predicate.value, value_json, claim.evidence_text,
                            alignment.start, alignment.end, claim.fact_type.value,
                            claim.model_confidence, decision.status.value, decision.reason,
                            extraction_version, now,
                        ),
                    )
            status = self._item_status(connection, item_id)
            connection.execute(
                "UPDATE knowledge_items SET status = ?, updated_at = ? WHERE id = ?",
                (status, now, item_id),
            )
        return claim_ids

    def repair_evidence_offsets(self, *, apply: bool = False) -> dict[str, int]:
        """Repair uniquely relocatable legacy offsets without touching decisions.

        The default is a dry run. Applying the repair updates only evidence offsets
        in one transaction; claim ids, values, artifacts, and append-only human
        decisions remain unchanged. Ambiguous or missing evidence is quarantined by
        the effective projection and must be resolved manually.
        """
        counts = {"exact": 0, "relocated": 0, "ambiguous": 0, "missing": 0}
        with self.database.transaction() as connection:
            rows = connection.execute(
                """SELECT c.id,c.evidence_text,c.evidence_start,c.evidence_end,a.content_text
                   FROM knowledge_claims c
                   JOIN knowledge_artifacts a ON a.id=c.artifact_id"""
            ).fetchall()
            for row in rows:
                alignment = align_evidence(
                    row["content_text"], row["evidence_text"],
                    row["evidence_start"], row["evidence_end"],
                )
                counts[alignment.status] += 1
                if apply and alignment.status == "relocated":
                    connection.execute(
                        "UPDATE knowledge_claims SET evidence_start=?,evidence_end=? WHERE id=?",
                        (alignment.start, alignment.end, row["id"]),
                    )
        return counts

    @staticmethod
    def _item_status(connection: sqlite3.Connection, item_id: str) -> str:
        unresolved_statuses = {
            row[0] for row in connection.execute(
                """SELECT c.policy_status FROM knowledge_claims c
                   WHERE c.item_id = ?
                     AND NOT EXISTS (SELECT 1 FROM knowledge_decisions d WHERE d.claim_id = c.id)""",
                (item_id,),
            )
        }
        if PolicyStatus.REVIEW_REQUIRED.value in unresolved_statuses:
            return "review_required"
        if not unresolved_statuses:
            total = connection.execute(
                "SELECT COUNT(*) FROM knowledge_claims WHERE item_id = ?", (item_id,)
            ).fetchone()[0]
            decided = connection.execute(
                """SELECT COUNT(DISTINCT c.id) FROM knowledge_claims c
                   JOIN knowledge_decisions d ON d.claim_id = c.id WHERE c.item_id = ?""",
                (item_id,),
            ).fetchone()[0]
            if total == 0 or decided != total:
                return "review_required"
        return "published"

    @staticmethod
    def _next_artifact_version(
        connection: sqlite3.Connection, item_id: str, asset_id: str | None, kind: str
    ) -> int:
        return connection.execute(
            """SELECT COALESCE(MAX(version), 0) + 1 FROM knowledge_artifacts
               WHERE item_id = ? AND asset_id IS ? AND kind = ?""",
            (item_id, asset_id, kind),
        ).fetchone()[0]

    def _ensure_normalized_artifact(
        self, connection: sqlite3.Connection, item_id: str, text: str, input_hash: str, now: str
    ) -> str:
        existing = connection.execute(
            """SELECT id FROM knowledge_artifacts
               WHERE item_id = ? AND kind = 'normalized_text'
                 AND (input_hash = ? OR content_text = ?)
               ORDER BY version DESC LIMIT 1""",
            (item_id, input_hash, text),
        ).fetchone()
        if existing:
            return existing["id"]
        artifact_id = str(uuid.uuid4())
        version = self._next_artifact_version(connection, item_id, None, "normalized_text")
        connection.execute(
            """INSERT INTO knowledge_artifacts(
                id, item_id, asset_id, kind, content_text, provider, model_id,
                prompt_version, input_hash, version, created_at
            ) VALUES (?, ?, NULL, 'normalized_text', ?, 'local', 'none',
                      'text-normalize-v1', ?, ?, ?)""",
            (artifact_id, item_id, text, input_hash, version, now),
        )
        return artifact_id
