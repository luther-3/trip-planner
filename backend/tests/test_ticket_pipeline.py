import json
from datetime import datetime, timedelta, timezone

from app.db import Database
from app.repositories.ticket_repository import TicketRepository
from app.services.ticket_pipeline import TicketResearchPipeline
from app.repositories.ticket_evidence_repository import TicketEvidenceBundle


def _db(tmp_path, *, visit_date="2026-08-01"):
    db = Database(tmp_path); db.initialize()
    plan = {"city": "北京", "start_date": visit_date, "end_date": visit_date, "days": [{"date": visit_date, "attractions": [{"name": "故宫", "address": "北京"}]}]}
    with db.transaction() as c:
        c.execute("INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) VALUES('t','v','now','now',1,'北京',?,?,?)", (visit_date, visit_date, json.dumps(plan, ensure_ascii=False)))
        c.execute("INSERT INTO trip_versions(id,trip_id,version_no,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) VALUES('v','t',1,1,'h','北京',?,?,?,'now')", (visit_date, visit_date, json.dumps(plan, ensure_ascii=False)))
    return db


def test_ticket_run_is_idempotent_and_pipeline_keeps_unknown_explicit(tmp_path):
    db = _db(tmp_path); repo = TicketRepository(db)
    first, replay = repo.create_run("t", idempotency_key="same", request={"source": "saved"})
    second, is_replay = repo.create_run("t", idempotency_key="same", request={"source": "saved"})
    assert replay is False and is_replay is True and second["id"] == first["id"]
    result = TicketResearchPipeline(repo).run(first["id"])
    assert result["status"] == "partial" or result["status"] == "ready"
    detail = repo.get_detail(first["id"])
    assert detail["items"][0]["status"] == "unknown"
    assert detail["items"][0]["official_open_at"] is None
    assert detail["items"][0]["suggested_check_at"] is not None


def test_model_budget_counts_calls_and_records_attempts(tmp_path):
    db = _db(tmp_path); repo = TicketRepository(db)
    run, _ = repo.create_run("t", idempotency_key="budget", request={}, config={"max_external_calls": 1})
    class Model:
        model_id = "mock"; provider = "mock"
        def __init__(self): self.calls = 0
        async def complete(self, prompt):
            self.calls += 1
            return "broken"  # forces repair, but max budget is one
    class Evidence:
        def get_plan_and_run(self, run_id):
            return json.loads(_db_plan()), {"id": run_id, "audit_run_id": None}
        def collect(self, **kwargs):
            return TicketEvidenceBundle(({"source_kind": "official", "authority": "official", "source_ref": "official", "source_url": "https://official.example", "title": "Museum", "excerpt": "Museum需预约", "fact": {}, "captured_at": "2026-01-01T00:00:00+00:00", "valid_until": None, "content_hash": "h", "is_stale": False},), (), "confirmed")
    model = Model()
    from app.adapters.extraction.ticket_rule_extractor import TicketRuleExtractor
    TicketResearchPipeline(repo, evidence_repository=Evidence(), extractor=TicketRuleExtractor(model), max_external_calls=1).run(run["id"])
    assert model.calls == 1
    with db.connect() as c:
        assert tuple(c.execute("SELECT status,error_code FROM ticket_source_attempts").fetchone()) == ("failed", "model_unavailable")


def _db_plan():
    return json.dumps({"city": "X", "start_date": "2026-08-01", "end_date": "2026-08-01", "days": [{"date": "2026-08-01", "attractions": [{"name": "Museum"}]}]})


def _future_plan():
    return json.dumps({"city": "北京", "start_date": "2026-11-15", "end_date": "2026-11-15", "days": [{"date": "2026-11-15", "attractions": [{"name": "故宫", "address": "北京"}]}]}, ensure_ascii=False)


def _fresh_official_evidence(now, *, duplicate=False):
    evidence = [{
        "source_kind": "official",
        "authority": "official",
        "source_ref": "fresh-official",
        "source_url": "https://official.example/reserve?scenicId=42&date=2026-11-15",
        "title": "故宫预约",
        "excerpt": "故宫门票提前7天10:00开放，需购票",
        "fact": {"requirement": "required", "reservation_type": "ticket_purchase"},
        "captured_at": now.isoformat(),
        "valid_until": (now + timedelta(days=7)).isoformat(),
        "content_hash": "fresh-official-evidence",
        "is_stale": False,
    }]
    if duplicate:
        evidence.append({
            **evidence[0],
            "source_ref": "fresh-official-copy",
            "content_hash": "fresh-official-evidence-copy",
        })
    return TicketEvidenceBundle(tuple(evidence), (), "confirmed")


def _run_without_model(repo, run_id, evidence_bundle):
    class Evidence:
        def get_plan_and_run(self, current_run_id):
            return json.loads(_future_plan()), {"id": current_run_id, "audit_run_id": None}

        def collect(self, **_kwargs):
            return evidence_bundle

    return TicketResearchPipeline(
        repo,
        evidence_repository=Evidence(),
    ).run(run_id)


def test_missing_model_with_fresh_evidence_saves_unknown_and_not_configured_attempt(tmp_path):
    db = _db(tmp_path, visit_date="2026-11-15"); repo = TicketRepository(db)
    run, _ = repo.create_run("t", idempotency_key="no-model-with-evidence", request={})
    now = datetime.now(timezone.utc)
    result = _run_without_model(
        repo, run["id"], _fresh_official_evidence(now, duplicate=True)
    )
    detail = repo.get_detail(run["id"])
    item = detail["items"][0]
    assert result["status"] == "partial"
    assert item["status"] == "unknown"
    assert item["requirement"] == "paid_ticket"
    assert item["release_rule"]["kind"] == "unknown"
    assert item["official_open_at"] is None and item["official_deadline"] is None
    assert item["official_url"] is None
    assert len(detail["source_attempts"]) == 1
    attempt = detail["source_attempts"][0]
    assert (attempt["status"], attempt["error_code"]) == ("not_configured", "model_not_configured")
    assert datetime.fromisoformat(attempt["started_at"]) <= datetime.fromisoformat(attempt["finished_at"])


def test_missing_model_without_evidence_saves_unknown_without_attempt(tmp_path):
    db = _db(tmp_path, visit_date="2026-11-15"); repo = TicketRepository(db)
    run, _ = repo.create_run("t", idempotency_key="no-model-no-evidence", request={})
    empty_evidence = TicketEvidenceBundle((), (), "unknown")
    result = _run_without_model(repo, run["id"], empty_evidence)
    detail = repo.get_detail(run["id"])
    item = detail["items"][0]
    assert result["status"] == "partial"
    assert item["status"] == "unknown"
    assert item["release_rule"]["kind"] == "unknown"
    assert item["official_open_at"] is None and item["official_deadline"] is None
    assert item["official_url"] is None
    assert detail["source_attempts"] == []


def test_configured_model_failure_keeps_unknown_and_failed_attempt(tmp_path):
    from app.adapters.extraction.ticket_rule_extractor import TicketRuleExtractor

    db = _db(tmp_path, visit_date="2026-11-15"); repo = TicketRepository(db)
    run, _ = repo.create_run("t", idempotency_key="model-failure", request={})
    now = datetime.now(timezone.utc)
    evidence = _fresh_official_evidence(now)

    class Model:
        model_id = "failing-model"
        provider = "fake"

        async def complete(self, _prompt):
            raise RuntimeError("controlled model failure")

    class Evidence:
        def get_plan_and_run(self, current_run_id):
            return json.loads(_future_plan()), {"id": current_run_id, "audit_run_id": None}

        def collect(self, **_kwargs):
            return evidence

    result = TicketResearchPipeline(
        repo,
        evidence_repository=Evidence(),
        extractor=TicketRuleExtractor(Model()),
    ).run(run["id"])
    detail = repo.get_detail(run["id"])
    item = detail["items"][0]
    assert result["status"] == "partial"
    assert item["status"] == "unknown"
    assert item["release_rule"]["kind"] == "unknown"
    assert item["official_open_at"] is None and item["official_deadline"] is None
    assert item["official_url"] is None
    assert len(detail["source_attempts"]) == 1
    attempt = detail["source_attempts"][0]
    assert (attempt["status"], attempt["error_code"]) == ("failed", "model_unavailable")
    assert attempt["started_at"] and attempt["finished_at"]


def test_expired_official_evidence_cannot_confirm_or_set_official_url(tmp_path):
    db = _db(tmp_path); repo = TicketRepository(db)
    run, _ = repo.create_run("t", idempotency_key="expired", request={}, config={"dynamic_ttl_days": 7})
    class Evidence:
        def get_plan_and_run(self, run_id): return json.loads(_db_plan()), {"id": run_id, "audit_run_id": None}
        def collect(self, **kwargs):
            return TicketEvidenceBundle(({"source_kind": "official", "authority": "official", "source_ref": "expired", "source_url": "https://official.example/book", "title": "Museum", "excerpt": "Museum需预约", "fact": {"requirement": "required", "reservation_type": "ticket_purchase"}, "captured_at": "2020-01-01T00:00:00+00:00", "valid_until": "2020-01-02T00:00:00+00:00", "content_hash": "h", "is_stale": False},), (), "confirmed")
    result = TicketResearchPipeline(repo, evidence_repository=Evidence()).run(run["id"])
    item = repo.get_detail(run["id"])["items"][0]
    assert result["status"] == "partial" and item["status"] == "unknown" and item["official_url"] is None


def test_fresh_official_overrides_stale_knowledge_without_poison(tmp_path):
    db = _db(tmp_path); repo = TicketRepository(db); run, _ = repo.create_run("t", idempotency_key="fresh-official", request={}, config={})
    class Evidence:
        def get_plan_and_run(self, run_id): return json.loads(_db_plan()), {"id": run_id, "audit_run_id": None}
        def collect(self, **kwargs):
            base = {"source_url": "https://official.example/book", "title": "Museum", "excerpt": "Museum需预约", "captured_at": "2026-01-01T00:00:00+00:00", "content_hash": "h", "is_stale": False}
            return TicketEvidenceBundle(({**base, "source_kind": "knowledge", "authority": "knowledge", "source_ref": "old", "fact": {"requirement": "not_required"}, "valid_until": "2020-01-01T00:00:00+00:00", "is_stale": True}, {**base, "source_kind": "official", "authority": "official", "source_ref": "fresh", "fact": {"requirement": "required", "reservation_type": "ticket_purchase"}, "valid_until": "2027-01-08T00:00:00+00:00"}), (), "confirmed")
    class Extractor:
        model = object(); last_call_count = 0
        def extract(self, source_text, **kwargs):
            from app.models.ticket import RealNameStatus, ReleaseRuleKind, TicketReleaseRule, TicketRequirement, TicketRuleCandidate
            self.last_call_count = 1
            return TicketRuleCandidate(target_pointer=kwargs["target_pointer"], target_label=kwargs["target_label"], requirement=TicketRequirement.PAID_TICKET, real_name_status=RealNameStatus.UNKNOWN, release_rule=TicketReleaseRule(kind=ReleaseRuleKind.NONE), rule_text="Museum需预约", evidence_spans={"target_label": "Museum", "requirement": "需预约", "release_rule": "", "rule_text": "Museum需预约"})
    TicketResearchPipeline(repo, evidence_repository=Evidence(), extractor=Extractor()).run(run["id"])
    item = repo.get_detail(run["id"])["items"][0]
    assert item["status"] == "confirmed" and item["official_url"] == "https://official.example/book"


def test_fresh_low_authority_cannot_replace_stale_official(tmp_path):
    db = _db(tmp_path); repo = TicketRepository(db); run, _ = repo.create_run("t", idempotency_key="fresh-knowledge", request={}, config={})
    class Evidence:
        def get_plan_and_run(self, run_id): return json.loads(_db_plan()), {"id": run_id, "audit_run_id": None}
        def collect(self, **kwargs):
            return TicketEvidenceBundle(({"source_kind": "official", "authority": "official", "source_ref": "old-official", "source_url": "https://official.example/book", "title": "Museum", "excerpt": "Museum需预约", "fact": {"requirement": "required", "reservation_type": "ticket_purchase"}, "captured_at": "2020-01-01T00:00:00+00:00", "valid_until": "2020-01-02T00:00:00+00:00", "content_hash": "o", "is_stale": True}, {"source_kind": "knowledge", "authority": "knowledge", "source_ref": "fresh-knowledge", "source_url": None, "title": "Museum", "excerpt": "Museum需预约", "fact": {"requirement": "required", "reservation_type": "ticket_purchase"}, "captured_at": "2026-01-01T00:00:00+00:00", "valid_until": "2026-01-08T00:00:00+00:00", "content_hash": "k", "is_stale": False}), (), "confirmed")
    class Extractor:
        model = object(); last_call_count = 0
        def extract(self, source_text, **kwargs):
            from app.models.ticket import RealNameStatus, ReleaseRuleKind, TicketReleaseRule, TicketRequirement, TicketRuleCandidate
            self.last_call_count = 1
            return TicketRuleCandidate(target_pointer=kwargs["target_pointer"], target_label=kwargs["target_label"], requirement=TicketRequirement.PAID_TICKET, real_name_status=RealNameStatus.UNKNOWN, release_rule=TicketReleaseRule(kind=ReleaseRuleKind.NONE), rule_text="Museum需预约", evidence_spans={"target_label": "Museum", "requirement": "需预约", "release_rule": "", "rule_text": "Museum需预约"})
    TicketResearchPipeline(repo, evidence_repository=Evidence(), extractor=Extractor()).run(run["id"])
    item = repo.get_detail(run["id"])["items"][0]
    assert item["status"] == "unknown" and item["official_url"] is None
