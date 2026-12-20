"""SQLite connection, migrations, and explicit transaction boundaries."""

from contextlib import contextmanager
from pathlib import Path
import hashlib
import json
import sqlite3
from typing import Iterator


MIGRATION_1 = """
CREATE TABLE sessions (
    token_hash TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    last_seen_at TEXT NOT NULL
);
CREATE TABLE trips (
    id TEXT PRIMARY KEY,
    schema_version INTEGER NOT NULL,
    city TEXT NOT NULL,
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    plan_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

MIGRATION_2 = """
CREATE TABLE knowledge_items (
    id TEXT PRIMARY KEY,
    input_type TEXT NOT NULL CHECK (input_type IN ('text', 'images')),
    source_url TEXT,
    city_hint TEXT,
    user_note TEXT,
    original_text TEXT,
    content_hash TEXT NOT NULL,
    status TEXT NOT NULL CHECK (status IN (
        'received', 'processing', 'review_required', 'published', 'failed', 'recycled'
    )),
    failure_code TEXT,
    failure_message TEXT,
    deleted_at TEXT,
    purge_after TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE knowledge_assets (
    id TEXT PRIMARY KEY,
    item_id TEXT NOT NULL REFERENCES knowledge_items(id) ON DELETE CASCADE,
    sequence_no INTEGER NOT NULL CHECK (sequence_no >= 0),
    kind TEXT NOT NULL CHECK (kind = 'image'),
    relative_path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    mime_type TEXT NOT NULL CHECK (mime_type IN ('image/jpeg', 'image/png', 'image/webp')),
    byte_size INTEGER NOT NULL CHECK (byte_size > 0),
    pixel_width INTEGER NOT NULL CHECK (pixel_width > 0),
    pixel_height INTEGER NOT NULL CHECK (pixel_height > 0),
    created_at TEXT NOT NULL,
    UNIQUE(item_id, sequence_no)
);
CREATE TABLE knowledge_artifacts (
    id TEXT PRIMARY KEY,
    item_id TEXT NOT NULL REFERENCES knowledge_items(id) ON DELETE CASCADE,
    asset_id TEXT REFERENCES knowledge_assets(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK (kind IN ('ocr_text', 'normalized_text', 'extraction_json')),
    content_text TEXT NOT NULL,
    provider TEXT NOT NULL,
    model_id TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    input_hash TEXT NOT NULL,
    version INTEGER NOT NULL CHECK (version > 0),
    created_at TEXT NOT NULL,
    UNIQUE(item_id, asset_id, kind, version)
);
CREATE TABLE knowledge_jobs (
    id TEXT PRIMARY KEY,
    item_id TEXT NOT NULL REFERENCES knowledge_items(id) ON DELETE CASCADE,
    job_type TEXT NOT NULL CHECK (job_type IN ('ocr', 'extract', 'purge')),
    status TEXT NOT NULL CHECK (status IN ('queued', 'leased', 'succeeded', 'retry_wait', 'failed')),
    attempt_count INTEGER NOT NULL CHECK (attempt_count >= 0),
    max_attempts INTEGER NOT NULL CHECK (max_attempts > 0),
    available_at TEXT NOT NULL,
    lease_owner TEXT,
    lease_expires_at TEXT,
    error_code TEXT,
    error_message TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE knowledge_entities (
    id TEXT PRIMARY KEY,
    entity_type TEXT NOT NULL CHECK (entity_type IN ('restaurant', 'attraction', 'itinerary_tip')),
    canonical_name TEXT NOT NULL,
    normalized_name TEXT NOT NULL,
    city TEXT,
    status TEXT NOT NULL CHECK (status IN ('active', 'needs_review', 'merged')),
    merged_into_id TEXT REFERENCES knowledge_entities(id),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE knowledge_claims (
    id TEXT PRIMARY KEY,
    entity_id TEXT NOT NULL REFERENCES knowledge_entities(id),
    item_id TEXT NOT NULL REFERENCES knowledge_items(id) ON DELETE CASCADE,
    artifact_id TEXT NOT NULL REFERENCES knowledge_artifacts(id),
    predicate TEXT NOT NULL,
    value_json TEXT NOT NULL,
    evidence_text TEXT NOT NULL,
    evidence_start INTEGER NOT NULL CHECK (evidence_start >= 0),
    evidence_end INTEGER NOT NULL CHECK (evidence_end > evidence_start),
    fact_type TEXT NOT NULL CHECK (fact_type IN ('soft', 'hard')),
    model_confidence REAL CHECK (model_confidence IS NULL OR (model_confidence >= 0 AND model_confidence <= 1)),
    policy_status TEXT NOT NULL CHECK (policy_status IN (
        'candidate', 'published', 'review_required', 'superseded', 'rejected'
    )),
    review_reason TEXT,
    machine_version INTEGER NOT NULL CHECK (machine_version > 0),
    created_at TEXT NOT NULL
);
CREATE TABLE knowledge_decisions (
    id TEXT PRIMARY KEY,
    claim_id TEXT NOT NULL REFERENCES knowledge_claims(id) ON DELETE CASCADE,
    decision TEXT NOT NULL CHECK (decision IN ('accept', 'reject', 'edit')),
    decided_value_json TEXT,
    reason TEXT,
    actor TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX idx_knowledge_items_status_created ON knowledge_items(status, created_at DESC);
CREATE INDEX idx_knowledge_assets_item ON knowledge_assets(item_id, sequence_no);
CREATE INDEX idx_knowledge_artifacts_item ON knowledge_artifacts(item_id, kind, version DESC);
CREATE INDEX idx_knowledge_jobs_available ON knowledge_jobs(status, available_at);
CREATE INDEX idx_knowledge_entities_lookup ON knowledge_entities(entity_type, normalized_name, city);
CREATE INDEX idx_knowledge_claims_review ON knowledge_claims(policy_status, created_at);
CREATE INDEX idx_knowledge_decisions_claim ON knowledge_decisions(claim_id, created_at DESC);
"""

MIGRATION_3_SCHEMA = """
ALTER TABLE trips RENAME TO trips_legacy;
CREATE TABLE trips (
    id TEXT PRIMARY KEY,
    current_version_id TEXT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    -- Compatibility mirrors for clients written against schema version 2.
    schema_version INTEGER NOT NULL DEFAULT 1,
    city TEXT NOT NULL DEFAULT '',
    start_date TEXT NOT NULL DEFAULT '',
    end_date TEXT NOT NULL DEFAULT '',
    plan_json TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE trip_versions (
    id TEXT PRIMARY KEY,
    trip_id TEXT NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
    version_no INTEGER NOT NULL CHECK(version_no > 0),
    parent_version_id TEXT REFERENCES trip_versions(id),
    plan_schema_version INTEGER NOT NULL,
    plan_hash TEXT NOT NULL,
    city TEXT NOT NULL,
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    plan_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(trip_id, version_no)
);
CREATE INDEX idx_trip_versions_trip_version ON trip_versions(trip_id, version_no DESC);
CREATE TABLE audit_runs (
    id TEXT PRIMARY KEY,
    trip_id TEXT NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
    trip_version_id TEXT NOT NULL REFERENCES trip_versions(id),
    trip_version_no INTEGER NOT NULL CHECK(trip_version_no > 0),
    plan_hash TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('queued','running','completed','partial','failed','cancelled')),
    idempotency_key_hash TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    config_snapshot TEXT NOT NULL,
    cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK(cancel_requested IN (0,1)),
    previous_run_id TEXT REFERENCES audit_runs(id),
    summary_json TEXT,
    error_code TEXT,
    error_message TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE(trip_id, idempotency_key_hash)
);
CREATE TABLE audit_findings (
    id TEXT PRIMARY KEY,
    audit_run_id TEXT NOT NULL REFERENCES audit_runs(id) ON DELETE CASCADE,
    rule_code TEXT NOT NULL,
    target_kind TEXT NOT NULL CHECK(target_kind IN ('trip','day','attraction','leg','booking')),
    target_pointer TEXT NOT NULL,
    target_label TEXT NOT NULL,
    target_hash TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('confirmed','risk','conflict','unknown','unavailable')),
    severity TEXT NOT NULL CHECK(severity IN ('info','warning','blocking')),
    message TEXT NOT NULL,
    details_json TEXT NOT NULL,
    checked_at TEXT NOT NULL,
    error_code TEXT,
    UNIQUE(audit_run_id, rule_code, target_pointer)
);
CREATE TABLE audit_source_attempts (
    id TEXT PRIMARY KEY,
    audit_run_id TEXT NOT NULL REFERENCES audit_runs(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    purpose TEXT NOT NULL,
    target_pointer TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('succeeded','not_configured','not_found','timeout','rejected','rate_limited','failed')),
    attempt_no INTEGER NOT NULL CHECK(attempt_no > 0),
    error_code TEXT,
    error_message TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE TABLE audit_evidence (
    id TEXT PRIMARY KEY,
    finding_id TEXT NOT NULL REFERENCES audit_findings(id) ON DELETE CASCADE,
    source_kind TEXT NOT NULL CHECK(source_kind IN ('knowledge_claim','amap_poi','amap_route','official_page')),
    authority_level TEXT NOT NULL CHECK(authority_level IN ('official','professional','user_confirmed','knowledge')),
    source_ref TEXT NOT NULL,
    source_url TEXT,
    title TEXT,
    excerpt TEXT,
    fact_json TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    valid_until TEXT,
    content_hash TEXT NOT NULL,
    is_stale INTEGER NOT NULL DEFAULT 0 CHECK(is_stale IN (0,1))
);
CREATE TABLE audit_patch_suggestions (
    id TEXT PRIMARY KEY,
    audit_run_id TEXT NOT NULL REFERENCES audit_runs(id) ON DELETE CASCADE,
    finding_id TEXT NOT NULL REFERENCES audit_findings(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK(kind IN ('remove_attraction','manual_action')),
    summary TEXT NOT NULL,
    rationale TEXT NOT NULL,
    base_plan_hash TEXT NOT NULL,
    operations_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE audit_booking_readiness (
    id TEXT PRIMARY KEY,
    audit_run_id TEXT NOT NULL REFERENCES audit_runs(id) ON DELETE CASCADE,
    finding_id TEXT REFERENCES audit_findings(id) ON DELETE SET NULL,
    target_pointer TEXT NOT NULL,
    requirement_status TEXT NOT NULL CHECK(requirement_status IN ('not_required','required','unknown','unavailable')),
    reservation_type TEXT NOT NULL CHECK(reservation_type IN ('free_reservation','timed_entry','ticket_purchase','on_site','unknown')),
    official_url TEXT,
    release_time_text TEXT,
    real_name_required INTEGER CHECK(real_name_required IS NULL OR real_name_required IN (0,1)),
    deadline_text TEXT,
    checked_at TEXT NOT NULL,
    UNIQUE(audit_run_id, target_pointer)
);
CREATE TABLE audit_patch_applications (
    id TEXT PRIMARY KEY,
    audit_run_id TEXT NOT NULL REFERENCES audit_runs(id) ON DELETE CASCADE,
    suggestion_id TEXT NOT NULL UNIQUE REFERENCES audit_patch_suggestions(id),
    idempotency_key_hash TEXT NOT NULL,
    base_version_id TEXT NOT NULL REFERENCES trip_versions(id),
    result_version_id TEXT NOT NULL UNIQUE REFERENCES trip_versions(id),
    created_at TEXT NOT NULL,
    UNIQUE(audit_run_id, idempotency_key_hash)
);
CREATE INDEX idx_audit_runs_trip_created ON audit_runs(trip_id, created_at DESC);
CREATE INDEX idx_audit_runs_status_created ON audit_runs(status, created_at);
CREATE INDEX idx_audit_findings_run_severity_status ON audit_findings(audit_run_id, severity, status);
CREATE INDEX idx_audit_evidence_finding ON audit_evidence(finding_id);
CREATE INDEX idx_audit_source_attempts_run_started ON audit_source_attempts(audit_run_id, started_at);
"""

MIGRATION_4_SCHEMA = """
ALTER TABLE knowledge_jobs RENAME TO knowledge_jobs_legacy;
CREATE TABLE jobs (
    id TEXT PRIMARY KEY,
    target_kind TEXT NOT NULL CHECK(target_kind IN ('knowledge_item','audit_run')),
    target_id TEXT NOT NULL,
    job_type TEXT NOT NULL CHECK(job_type IN ('knowledge_ocr','knowledge_extract','knowledge_purge','trip_audit')),
    status TEXT NOT NULL CHECK(status IN ('queued','leased','succeeded','retry_wait','failed','cancelled')),
    attempt_count INTEGER NOT NULL CHECK(attempt_count >= 0),
    max_attempts INTEGER NOT NULL CHECK(max_attempts > 0),
    available_at TEXT NOT NULL,
    lease_owner TEXT,
    lease_expires_at TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK(cancel_requested IN (0,1)),
    error_code TEXT,
    error_message TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
INSERT INTO jobs(
    id,target_kind,target_id,job_type,status,attempt_count,max_attempts,available_at,
    lease_owner,lease_expires_at,cancel_requested,error_code,error_message,created_at,updated_at
)
SELECT id,'knowledge_item',item_id,
       CASE job_type WHEN 'ocr' THEN 'knowledge_ocr' WHEN 'extract' THEN 'knowledge_extract' ELSE 'knowledge_purge' END,
       status,attempt_count,max_attempts,available_at,lease_owner,lease_expires_at,0,
       error_code,error_message,created_at,updated_at
FROM knowledge_jobs_legacy;
CREATE INDEX idx_jobs_available ON jobs(status, available_at, created_at);
CREATE UNIQUE INDEX idx_jobs_active_target ON jobs(target_kind, target_id, job_type)
WHERE status IN ('queued','leased','retry_wait');
CREATE VIEW knowledge_jobs AS
SELECT id, target_id AS item_id,
       CASE job_type WHEN 'knowledge_ocr' THEN 'ocr' WHEN 'knowledge_extract' THEN 'extract' ELSE 'purge' END AS job_type,
       status,attempt_count,max_attempts,available_at,lease_owner,lease_expires_at,error_code,error_message,created_at,updated_at
FROM jobs WHERE target_kind='knowledge_item';
CREATE TRIGGER knowledge_jobs_delete INSTEAD OF DELETE ON knowledge_jobs
BEGIN DELETE FROM jobs WHERE id=OLD.id; END;
CREATE TRIGGER knowledge_jobs_insert INSTEAD OF INSERT ON knowledge_jobs
BEGIN
  INSERT INTO jobs(id,target_kind,target_id,job_type,status,attempt_count,max_attempts,available_at,lease_owner,lease_expires_at,error_code,error_message,created_at,updated_at)
  VALUES (NEW.id,'knowledge_item',NEW.item_id,
          CASE NEW.job_type WHEN 'ocr' THEN 'knowledge_ocr' WHEN 'extract' THEN 'knowledge_extract' ELSE 'knowledge_purge' END,
          NEW.status,NEW.attempt_count,NEW.max_attempts,NEW.available_at,NEW.lease_owner,NEW.lease_expires_at,NEW.error_code,NEW.error_message,NEW.created_at,NEW.updated_at);
END;
"""

MIGRATION_5_SCHEMA = """
CREATE TABLE hotel_search_sessions (
    id TEXT PRIMARY KEY,
    trip_id TEXT NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
    trip_version_id TEXT NOT NULL REFERENCES trip_versions(id),
    trip_version_no INTEGER NOT NULL CHECK(trip_version_no > 0),
    plan_hash TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('queued','discovering','ready','partial','failed','cancelled')),
    transportation TEXT NOT NULL CHECK(transportation IN ('public_transit','taxi')),
    context_json TEXT NOT NULL,
    context_hash TEXT NOT NULL,
    config_snapshot TEXT NOT NULL,
    idempotency_key_hash TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK(cancel_requested IN (0,1)),
    summary_json TEXT,
    error_code TEXT,
    error_message TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE(trip_id,idempotency_key_hash)
);
CREATE TABLE hotel_imports (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES hotel_search_sessions(id) ON DELETE CASCADE,
    purpose TEXT NOT NULL CHECK(purpose IN ('main','departure')),
    input_type TEXT NOT NULL CHECK(input_type IN ('text','images')),
    source_platform TEXT NOT NULL,
    source_url TEXT,
    status TEXT NOT NULL CHECK(status IN ('received','processing','review_required','confirmed','failed','recycled')),
    original_text TEXT,
    content_hash TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    failure_code TEXT,
    failure_message TEXT,
    deleted_at TEXT,
    purge_after TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK((input_type='text' AND original_text IS NOT NULL) OR input_type='images'),
    CHECK((status='recycled' AND deleted_at IS NOT NULL AND purge_after IS NOT NULL) OR status!='recycled')
);
CREATE TABLE hotel_import_assets (
    id TEXT PRIMARY KEY,
    import_id TEXT NOT NULL REFERENCES hotel_imports(id) ON DELETE CASCADE,
    sequence_no INTEGER NOT NULL CHECK(sequence_no >= 0),
    kind TEXT NOT NULL CHECK(kind='image'),
    relative_path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    mime_type TEXT NOT NULL CHECK(mime_type IN ('image/jpeg','image/png','image/webp')),
    byte_size INTEGER NOT NULL CHECK(byte_size > 0),
    pixel_width INTEGER NOT NULL CHECK(pixel_width > 0),
    pixel_height INTEGER NOT NULL CHECK(pixel_height > 0),
    created_at TEXT NOT NULL,
    UNIQUE(import_id,sequence_no)
);
CREATE TABLE hotel_import_artifacts (
    id TEXT PRIMARY KEY,
    import_id TEXT NOT NULL REFERENCES hotel_imports(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK(kind IN ('ocr_text','extraction_json')),
    version INTEGER NOT NULL CHECK(version > 0),
    content_text TEXT NOT NULL,
    provider TEXT NOT NULL,
    model_id TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    source_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(import_id,kind,version)
);
CREATE TABLE hotel_properties (
    id TEXT PRIMARY KEY,
    city TEXT NOT NULL,
    canonical_name TEXT NOT NULL,
    canonical_address TEXT,
    longitude REAL CHECK(longitude IS NULL OR (longitude >= -180 AND longitude <= 180)),
    latitude REAL CHECK(latitude IS NULL OR (latitude >= -90 AND latitude <= 90)),
    amap_poi_id TEXT,
    resolution_status TEXT NOT NULL CHECK(resolution_status IN ('resolved','review_required','rejected')),
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    CHECK((longitude IS NULL AND latitude IS NULL) OR (longitude IS NOT NULL AND latitude IS NOT NULL))
);
CREATE TABLE hotel_property_source_ids (
    id TEXT PRIMARY KEY,
    provider TEXT NOT NULL,
    source_property_id TEXT NOT NULL,
    property_id TEXT NOT NULL REFERENCES hotel_properties(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    UNIQUE(provider,source_property_id,property_id),
    UNIQUE(provider,source_property_id)
);
CREATE TABLE hotel_offer_snapshots (
    id TEXT PRIMARY KEY,
    import_id TEXT NOT NULL REFERENCES hotel_imports(id) ON DELETE CASCADE,
    property_id TEXT NOT NULL REFERENCES hotel_properties(id),
    artifact_id TEXT NOT NULL REFERENCES hotel_import_artifacts(id),
    source_platform TEXT NOT NULL,
    source_offer_ref TEXT,
    context_hash TEXT NOT NULL,
    check_in_date TEXT NOT NULL,
    check_out_date TEXT NOT NULL,
    adults INTEGER NOT NULL CHECK(adults >= 1),
    children INTEGER NOT NULL CHECK(children >= 0),
    rooms INTEGER NOT NULL CHECK(rooms >= 1),
    currency TEXT NOT NULL CHECK(currency='CNY'),
    hotel_name TEXT NOT NULL,
    address TEXT,
    displayed_price_minor INTEGER NOT NULL CHECK(displayed_price_minor > 0),
    price_scope TEXT NOT NULL CHECK(price_scope IN ('per_room_per_night','all_rooms_per_night','stay_total_all_rooms')),
    tax_status TEXT NOT NULL CHECK(tax_status IN ('included','excluded','unknown')),
    normalized_total_price_minor INTEGER NOT NULL CHECK(normalized_total_price_minor > 0),
    availability TEXT NOT NULL CHECK(availability IN ('available','unavailable','unknown')),
    room_name TEXT,
    rating_text TEXT,
    review_count INTEGER CHECK(review_count IS NULL OR review_count >= 0),
    opening_text TEXT,
    brand_text TEXT,
    captured_at TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    confirmed_by TEXT NOT NULL CHECK(confirmed_by='local_user'),
    confirmation_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    CHECK(check_out_date > check_in_date),
    CHECK(expires_at > captured_at),
    UNIQUE(import_id,property_id,confirmation_hash)
);
CREATE TABLE hotel_property_evidence (
    id TEXT PRIMARY KEY,
    property_id TEXT NOT NULL REFERENCES hotel_properties(id) ON DELETE CASCADE,
    field TEXT NOT NULL CHECK(field IN ('opening_date','brand_id')),
    value_json TEXT NOT NULL,
    precision TEXT CHECK(precision IS NULL OR precision IN ('day','month','year')),
    source_kind TEXT NOT NULL CHECK(source_kind IN ('official_page','accommodation_source','user_paste')),
    provider TEXT NOT NULL,
    source_platform TEXT,
    source_url TEXT,
    title TEXT,
    excerpt TEXT NOT NULL CHECK(length(excerpt) <= 2000),
    content_hash TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    valid_until TEXT,
    status TEXT NOT NULL CHECK(status IN ('candidate','confirmed','conflict','rejected')),
    CHECK((field='opening_date' AND precision IS NOT NULL) OR (field='brand_id' AND precision IS NULL)),
    UNIQUE(property_id,field,content_hash)
);
CREATE TABLE hotel_review_issues (
    id TEXT PRIMARY KEY,
    issue_kind TEXT NOT NULL CHECK(issue_kind IN ('property_match','core_field_conflict','evidence_conflict')),
    target_kind TEXT NOT NULL CHECK(target_kind IN ('hotel_import','hotel_property','hotel_offer_snapshot')),
    target_id TEXT NOT NULL,
    details_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('open','resolved','rejected')),
    resolution_json TEXT,
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    updated_at TEXT NOT NULL,
    CHECK((status='open' AND resolved_at IS NULL) OR status!='open')
);
CREATE TABLE hotel_import_confirmations (
    id TEXT PRIMARY KEY,
    import_id TEXT NOT NULL REFERENCES hotel_imports(id) ON DELETE CASCADE,
    artifact_id TEXT NOT NULL REFERENCES hotel_import_artifacts(id),
    idempotency_key_hash TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    snapshot_ids_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(import_id,idempotency_key_hash)
);
CREATE INDEX idx_hotel_sessions_status_created ON hotel_search_sessions(status,created_at DESC);
CREATE INDEX idx_hotel_imports_session_status ON hotel_imports(session_id,status,created_at DESC);
CREATE UNIQUE INDEX idx_hotel_imports_active_content ON hotel_imports(session_id,source_platform,content_hash)
WHERE deleted_at IS NULL;
CREATE UNIQUE INDEX idx_hotel_properties_amap_poi ON hotel_properties(amap_poi_id) WHERE amap_poi_id IS NOT NULL;
CREATE INDEX idx_hotel_properties_city_name ON hotel_properties(city,canonical_name);
CREATE INDEX idx_hotel_snapshots_context_expiry ON hotel_offer_snapshots(context_hash,expires_at);
CREATE INDEX idx_hotel_snapshots_property_created ON hotel_offer_snapshots(property_id,created_at DESC);
CREATE INDEX idx_hotel_evidence_property_field_status ON hotel_property_evidence(property_id,field,status);
CREATE INDEX idx_hotel_review_open_target ON hotel_review_issues(target_kind,target_id) WHERE status='open';
CREATE TRIGGER hotel_import_assets_no_update BEFORE UPDATE ON hotel_import_assets
BEGIN SELECT RAISE(ABORT,'hotel import assets are immutable'); END;
CREATE TRIGGER hotel_import_artifacts_no_update BEFORE UPDATE ON hotel_import_artifacts
BEGIN SELECT RAISE(ABORT,'hotel import artifacts are immutable'); END;
CREATE TRIGGER hotel_offer_snapshots_no_update BEFORE UPDATE ON hotel_offer_snapshots
BEGIN SELECT RAISE(ABORT,'hotel offer snapshots are immutable'); END;
"""

MIGRATION_6_SCHEMA = """
CREATE TABLE hotel_recommended_areas (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES hotel_search_sessions(id) ON DELETE CASCADE,
    purpose TEXT NOT NULL CHECK(purpose IN ('main','departure')),
    name TEXT NOT NULL,
    center_longitude REAL NOT NULL CHECK(center_longitude >= -180 AND center_longitude <= 180),
    center_latitude REAL NOT NULL CHECK(center_latitude >= -90 AND center_latitude <= 90),
    radius_meters INTEGER NOT NULL CHECK(radius_meters > 0),
    source_kind TEXT NOT NULL CHECK(source_kind IN ('derived','custom')),
    selection_status TEXT NOT NULL CHECK(selection_status IN ('suggested','accepted','excluded')),
    metrics_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(session_id,id)
);
CREATE TABLE hotel_discovered_properties (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES hotel_search_sessions(id) ON DELETE CASCADE,
    area_id TEXT REFERENCES hotel_recommended_areas(id) ON DELETE SET NULL,
    property_id TEXT REFERENCES hotel_properties(id) ON DELETE SET NULL,
    amap_poi_id TEXT NOT NULL,
    name TEXT NOT NULL,
    address TEXT,
    longitude REAL NOT NULL CHECK(longitude >= -180 AND longitude <= 180),
    latitude REAL NOT NULL CHECK(latitude >= -90 AND latitude <= 90),
    status TEXT NOT NULL CHECK(status IN ('pending_price','imported','rejected')),
    source_ref TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(session_id,amap_poi_id)
);
CREATE TABLE hotel_decision_runs (
    id TEXT PRIMARY KEY,
    trip_id TEXT NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
    trip_version_id TEXT NOT NULL REFERENCES trip_versions(id),
    trip_version_no INTEGER NOT NULL CHECK(trip_version_no > 0),
    plan_hash TEXT NOT NULL,
    session_id TEXT NOT NULL REFERENCES hotel_search_sessions(id) ON DELETE CASCADE,
    input_hash TEXT NOT NULL,
    accepted_area_ids_json TEXT NOT NULL,
    transportation TEXT NOT NULL CHECK(transportation IN ('public_transit','taxi')),
    max_total_price_minor INTEGER NOT NULL CHECK(max_total_price_minor > 0),
    departure_json TEXT,
    brand_allowlist_json TEXT NOT NULL,
    config_snapshot TEXT NOT NULL,
    provider_budget_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('queued','running','completed','partial','failed','cancelled')),
    idempotency_key_hash TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK(cancel_requested IN (0,1)),
    summary_json TEXT,
    error_code TEXT,
    error_message TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE(session_id,idempotency_key_hash)
);
CREATE TABLE hotel_decision_inputs (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES hotel_decision_runs(id) ON DELETE CASCADE,
    snapshot_id TEXT REFERENCES hotel_offer_snapshots(id) ON DELETE SET NULL,
    snapshot_hash TEXT NOT NULL,
    property_id TEXT NOT NULL REFERENCES hotel_properties(id),
    source_platform TEXT NOT NULL,
    source_deleted INTEGER NOT NULL DEFAULT 0 CHECK(source_deleted IN (0,1)),
    fixed_facts_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(run_id,snapshot_hash)
);
CREATE TABLE hotel_route_metrics (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES hotel_decision_runs(id) ON DELETE CASCADE,
    property_id TEXT NOT NULL REFERENCES hotel_properties(id),
    leg_key TEXT NOT NULL,
    direction TEXT NOT NULL CHECK(direction IN ('outbound','return','metro','departure')),
    trip_date TEXT,
    origin_name TEXT NOT NULL,
    destination_name TEXT NOT NULL,
    route_mode TEXT NOT NULL CHECK(route_mode IN ('public_transit','taxi','walking')),
    distance_meters INTEGER NOT NULL CHECK(distance_meters >= 0),
    duration_seconds INTEGER NOT NULL CHECK(duration_seconds >= 0),
    walking_distance_meters INTEGER CHECK(walking_distance_meters IS NULL OR walking_distance_meters >= 0),
    transfer_count INTEGER CHECK(transfer_count IS NULL OR transfer_count >= 0),
    source_ref TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    UNIQUE(run_id,property_id,leg_key,route_mode)
);
CREATE TABLE hotel_source_attempts (
    id TEXT PRIMARY KEY,
    session_id TEXT REFERENCES hotel_search_sessions(id) ON DELETE CASCADE,
    run_id TEXT REFERENCES hotel_decision_runs(id) ON DELETE CASCADE,
    property_id TEXT REFERENCES hotel_properties(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    purpose TEXT NOT NULL,
    target_ref TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('succeeded','not_configured','not_found','timeout','rejected','rate_limited','failed')),
    attempt_no INTEGER NOT NULL CHECK(attempt_no > 0),
    error_code TEXT,
    error_message TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT,
    CHECK(session_id IS NOT NULL OR run_id IS NOT NULL OR property_id IS NOT NULL)
);
CREATE TABLE hotel_decision_candidates (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES hotel_decision_runs(id) ON DELETE CASCADE,
    property_id TEXT NOT NULL REFERENCES hotel_properties(id),
    snapshot_id TEXT REFERENCES hotel_offer_snapshots(id) ON DELETE SET NULL,
    eligibility TEXT NOT NULL CHECK(eligibility IN ('eligible','pending_price','ineligible','route_unknown','evidence_unknown')),
    eligibility_reasons_json TEXT NOT NULL,
    newness_tier INTEGER CHECK(newness_tier IS NULL OR newness_tier IN (0,1)),
    opening_status TEXT NOT NULL CHECK(opening_status IN ('verified_new','verified_not_new','unknown','conflict')),
    maturity_risk INTEGER NOT NULL DEFAULT 0 CHECK(maturity_risk IN (0,1)),
    total_commute_seconds INTEGER CHECK(total_commute_seconds IS NULL OR total_commute_seconds >= 0),
    worst_day_commute_seconds INTEGER CHECK(worst_day_commute_seconds IS NULL OR worst_day_commute_seconds >= 0),
    total_transfer_count INTEGER CHECK(total_transfer_count IS NULL OR total_transfer_count >= 0),
    metro_entrance_walk_meters INTEGER CHECK(metro_entrance_walk_meters IS NULL OR metro_entrance_walk_meters >= 0),
    normalized_total_price_minor INTEGER CHECK(normalized_total_price_minor IS NULL OR normalized_total_price_minor > 0),
    comparable_group TEXT,
    strict_rank INTEGER CHECK(strict_rank IS NULL OR strict_rank > 0),
    candidate_slot TEXT NOT NULL CHECK(candidate_slot IN ('strict_1','strict_2','alternative','unselected')),
    alternative_dimensions_json TEXT NOT NULL,
    alternative_score REAL CHECK(alternative_score IS NULL OR alternative_score >= 0),
    explanation TEXT NOT NULL,
    evidence_ids_json TEXT NOT NULL,
    route_metric_ids_json TEXT NOT NULL,
    fixed_facts_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(run_id,property_id)
);
CREATE INDEX idx_hotel_areas_session_selection ON hotel_recommended_areas(session_id,selection_status);
CREATE INDEX idx_hotel_discovered_session_status ON hotel_discovered_properties(session_id,status);
CREATE INDEX idx_hotel_decision_runs_status_created ON hotel_decision_runs(status,created_at);
CREATE INDEX idx_hotel_decision_inputs_run ON hotel_decision_inputs(run_id);
CREATE INDEX idx_hotel_routes_run_property ON hotel_route_metrics(run_id,property_id);
CREATE INDEX idx_hotel_source_attempts_run_started ON hotel_source_attempts(run_id,started_at);
CREATE INDEX idx_hotel_candidates_run_slot ON hotel_decision_candidates(run_id,candidate_slot,strict_rank);
DROP TRIGGER knowledge_jobs_delete;
DROP TRIGGER knowledge_jobs_insert;
DROP VIEW knowledge_jobs;
DROP INDEX idx_jobs_available;
DROP INDEX idx_jobs_active_target;
ALTER TABLE jobs RENAME TO jobs_legacy_v4;
CREATE TABLE jobs (
    id TEXT PRIMARY KEY,
    target_kind TEXT NOT NULL CHECK(target_kind IN ('knowledge_item','audit_run','hotel_import','hotel_search_session','hotel_property','hotel_decision_run')),
    target_id TEXT NOT NULL,
    job_type TEXT NOT NULL CHECK(job_type IN ('knowledge_ocr','knowledge_extract','knowledge_purge','trip_audit','hotel_ocr','hotel_extract','hotel_discover','hotel_evidence','hotel_decide')),
    status TEXT NOT NULL CHECK(status IN ('queued','leased','succeeded','retry_wait','failed','cancelled')),
    attempt_count INTEGER NOT NULL CHECK(attempt_count >= 0),
    max_attempts INTEGER NOT NULL CHECK(max_attempts > 0),
    available_at TEXT NOT NULL,
    lease_owner TEXT,
    lease_expires_at TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK(cancel_requested IN (0,1)),
    error_code TEXT,
    error_message TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
INSERT INTO jobs(
    id,target_kind,target_id,job_type,status,attempt_count,max_attempts,available_at,
    lease_owner,lease_expires_at,cancel_requested,error_code,error_message,created_at,updated_at
)
SELECT id,target_kind,target_id,job_type,status,attempt_count,max_attempts,available_at,
       lease_owner,lease_expires_at,cancel_requested,error_code,error_message,created_at,updated_at
FROM jobs_legacy_v4;
CREATE INDEX idx_jobs_available ON jobs(status,available_at,created_at);
CREATE UNIQUE INDEX idx_jobs_active_target ON jobs(target_kind,target_id,job_type)
WHERE status IN ('queued','leased','retry_wait');
CREATE VIEW knowledge_jobs AS
SELECT id,target_id AS item_id,
       CASE job_type WHEN 'knowledge_ocr' THEN 'ocr' WHEN 'knowledge_extract' THEN 'extract' ELSE 'purge' END AS job_type,
       status,attempt_count,max_attempts,available_at,lease_owner,lease_expires_at,error_code,error_message,created_at,updated_at
FROM jobs WHERE target_kind='knowledge_item';
CREATE TRIGGER knowledge_jobs_delete INSTEAD OF DELETE ON knowledge_jobs
BEGIN DELETE FROM jobs WHERE id=OLD.id; END;
CREATE TRIGGER knowledge_jobs_insert INSTEAD OF INSERT ON knowledge_jobs
BEGIN
  INSERT INTO jobs(id,target_kind,target_id,job_type,status,attempt_count,max_attempts,available_at,lease_owner,lease_expires_at,error_code,error_message,created_at,updated_at)
  VALUES (NEW.id,'knowledge_item',NEW.item_id,
          CASE NEW.job_type WHEN 'ocr' THEN 'knowledge_ocr' WHEN 'extract' THEN 'knowledge_extract' ELSE 'knowledge_purge' END,
          NEW.status,NEW.attempt_count,NEW.max_attempts,NEW.available_at,NEW.lease_owner,NEW.lease_expires_at,NEW.error_code,NEW.error_message,NEW.created_at,NEW.updated_at);
END;
"""

MIGRATION_7_SCHEMA = """
CREATE TABLE hotel_list_batches (
    id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL REFERENCES hotel_search_sessions(id) ON DELETE CASCADE,
    purpose TEXT NOT NULL CHECK(purpose IN ('main','departure')),
    source_platform TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('received','processing','partial','review_required','shortlist_ready','confirmed','archived','failed','recycled')),
    query_context_json TEXT NOT NULL,
    query_context_hash TEXT NOT NULL,
    filter_claims_json TEXT NOT NULL,
    sort_label TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    partial_ack_hash TEXT,
    failure_code TEXT,
    failure_message TEXT,
    deleted_at TEXT,
    purge_after TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE hotel_active_list_batches (
    session_id TEXT PRIMARY KEY REFERENCES hotel_search_sessions(id) ON DELETE CASCADE,
    batch_id TEXT NOT NULL UNIQUE REFERENCES hotel_list_batches(id) ON DELETE CASCADE,
    expected_version INTEGER NOT NULL CHECK(expected_version > 0),
    updated_at TEXT NOT NULL
);
CREATE TABLE hotel_list_assets (
    id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES hotel_list_batches(id) ON DELETE CASCADE,
    sequence_no INTEGER NOT NULL CHECK(sequence_no >= 0),
    role TEXT NOT NULL CHECK(role IN ('original','supplement')),
    relative_path TEXT NOT NULL,
    sha256 TEXT NOT NULL,
    mime_type TEXT NOT NULL CHECK(mime_type IN ('image/jpeg','image/png','image/webp')),
    byte_size INTEGER NOT NULL CHECK(byte_size > 0),
    pixel_width INTEGER NOT NULL CHECK(pixel_width > 0),
    pixel_height INTEGER NOT NULL CHECK(pixel_height > 0),
    created_at TEXT NOT NULL,
    UNIQUE(batch_id,sequence_no,role)
);
CREATE TABLE hotel_list_slices (
    id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES hotel_list_batches(id) ON DELETE CASCADE,
    asset_id TEXT NOT NULL REFERENCES hotel_list_assets(id) ON DELETE CASCADE,
    processing_version TEXT NOT NULL,
    sequence_no INTEGER NOT NULL CHECK(sequence_no >= 0),
    y_start INTEGER NOT NULL CHECK(y_start >= 0),
    y_end INTEGER NOT NULL CHECK(y_end > y_start),
    pixel_width INTEGER NOT NULL CHECK(pixel_width > 0),
    pixel_height INTEGER NOT NULL CHECK(pixel_height > 0),
    overlap_top INTEGER NOT NULL CHECK(overlap_top >= 0),
    overlap_bottom INTEGER NOT NULL CHECK(overlap_bottom >= 0),
    source_hash TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('pending','processing','succeeded','failed')),
    failure_code TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(asset_id,processing_version,sequence_no)
);
CREATE TABLE hotel_list_artifacts (
    id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES hotel_list_batches(id) ON DELETE CASCADE,
    slice_id TEXT NOT NULL REFERENCES hotel_list_slices(id) ON DELETE CASCADE,
    kind TEXT NOT NULL CHECK(kind IN ('ocr_text','card_extraction_json')),
    version INTEGER NOT NULL CHECK(version > 0),
    content_text TEXT NOT NULL,
    provider TEXT NOT NULL,
    model_id TEXT NOT NULL,
    prompt_version TEXT NOT NULL,
    source_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(slice_id,kind,version)
);
CREATE TABLE hotel_list_card_observations (
    id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES hotel_list_batches(id) ON DELETE CASCADE,
    slice_id TEXT NOT NULL REFERENCES hotel_list_slices(id) ON DELETE CASCADE,
    artifact_id TEXT NOT NULL REFERENCES hotel_list_artifacts(id) ON DELETE CASCADE,
    card_order INTEGER NOT NULL CHECK(card_order >= 0),
    data_json TEXT NOT NULL,
    evidence_json TEXT NOT NULL,
    completeness TEXT NOT NULL CHECK(completeness IN ('complete','top_cut','bottom_cut','uncertain')),
    observation_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(slice_id,observation_hash)
);
CREATE TABLE hotel_list_candidates (
    id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES hotel_list_batches(id) ON DELETE CASCADE,
    logical_key TEXT NOT NULL,
    version INTEGER NOT NULL CHECK(version > 0),
    data_json TEXT NOT NULL,
    source_observation_ids_json TEXT NOT NULL,
    merge_reason_codes_json TEXT NOT NULL,
    property_id TEXT REFERENCES hotel_properties(id) ON DELETE SET NULL,
    resolution_status TEXT NOT NULL CHECK(resolution_status IN ('unresolved','resolved','review_required','rejected')),
    status TEXT NOT NULL CHECK(status IN ('usable','issue','excluded')),
    created_at TEXT NOT NULL,
    UNIQUE(batch_id,logical_key,version)
);
CREATE TABLE hotel_list_issues (
    id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES hotel_list_batches(id) ON DELETE CASCADE,
    issue_kind TEXT NOT NULL CHECK(issue_kind IN ('tile_failed','truncated_card','low_quality','suspected_duplicate','property_match','context_conflict')),
    target_kind TEXT NOT NULL CHECK(target_kind IN ('batch','asset','slice','observation','candidate')),
    target_id TEXT NOT NULL,
    details_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('open','resolved','dismissed')),
    resolution_json TEXT,
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE TABLE hotel_list_supplements (
    id TEXT PRIMARY KEY,
    issue_id TEXT NOT NULL REFERENCES hotel_list_issues(id) ON DELETE CASCADE,
    asset_id TEXT NOT NULL REFERENCES hotel_list_assets(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL,
    UNIQUE(issue_id,asset_id)
);
CREATE TABLE hotel_list_route_metrics (
    id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES hotel_list_batches(id) ON DELETE CASCADE,
    candidate_id TEXT NOT NULL REFERENCES hotel_list_candidates(id) ON DELETE CASCADE,
    property_id TEXT NOT NULL REFERENCES hotel_properties(id),
    context_hash TEXT NOT NULL,
    metric_kind TEXT NOT NULL,
    metrics_json TEXT NOT NULL,
    source_refs_json TEXT NOT NULL,
    captured_at TEXT NOT NULL
);
CREATE TABLE hotel_shortlist_versions (
    id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL REFERENCES hotel_list_batches(id) ON DELETE CASCADE,
    version INTEGER NOT NULL CHECK(version > 0),
    kind TEXT NOT NULL CHECK(kind IN ('auto_draft','proposal','user_override')),
    supersedes_id TEXT REFERENCES hotel_shortlist_versions(id),
    candidate_digest TEXT NOT NULL,
    config_snapshot TEXT NOT NULL,
    partial_acknowledged INTEGER NOT NULL CHECK(partial_acknowledged IN (0,1)),
    created_at TEXT NOT NULL,
    UNIQUE(batch_id,version)
);
CREATE TABLE hotel_shortlist_entries (
    id TEXT PRIMARY KEY,
    shortlist_version_id TEXT NOT NULL REFERENCES hotel_shortlist_versions(id) ON DELETE CASCADE,
    candidate_id TEXT NOT NULL REFERENCES hotel_list_candidates(id),
    property_id TEXT NOT NULL REFERENCES hotel_properties(id),
    slot TEXT NOT NULL CHECK(slot IN ('core_1','core_2','core_3','diversity_price','diversity_area_or_newness')),
    position INTEGER NOT NULL CHECK(position BETWEEN 1 AND 5),
    reason_codes_json TEXT NOT NULL,
    metrics_json TEXT NOT NULL,
    replaced_entry_id TEXT REFERENCES hotel_shortlist_entries(id),
    created_at TEXT NOT NULL,
    UNIQUE(shortlist_version_id,slot),
    UNIQUE(shortlist_version_id,candidate_id),
    UNIQUE(shortlist_version_id,property_id),
    UNIQUE(shortlist_version_id,position)
);
CREATE TABLE hotel_shortlist_confirmations (
    id TEXT PRIMARY KEY,
    shortlist_version_id TEXT NOT NULL UNIQUE REFERENCES hotel_shortlist_versions(id),
    idempotency_key_hash TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    actor TEXT NOT NULL CHECK(actor='local_user'),
    created_at TEXT NOT NULL
);
CREATE TABLE hotel_detail_links (
    id TEXT PRIMARY KEY,
    import_id TEXT NOT NULL UNIQUE REFERENCES hotel_imports(id) ON DELETE CASCADE,
    batch_id TEXT NOT NULL REFERENCES hotel_list_batches(id),
    shortlist_version_id TEXT NOT NULL REFERENCES hotel_shortlist_versions(id),
    candidate_id TEXT NOT NULL REFERENCES hotel_list_candidates(id),
    query_context_hash TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX idx_hotel_list_batches_session_status ON hotel_list_batches(session_id,status,created_at);
CREATE INDEX idx_hotel_list_slices_batch_status ON hotel_list_slices(batch_id,status,sequence_no);
CREATE INDEX idx_hotel_list_candidates_batch_status ON hotel_list_candidates(batch_id,status,logical_key,version);
CREATE INDEX idx_hotel_list_issues_batch_status ON hotel_list_issues(batch_id,status,issue_kind);
CREATE INDEX idx_hotel_shortlist_versions_batch_version ON hotel_shortlist_versions(batch_id,version);
CREATE TRIGGER hotel_shortlist_entry_limit BEFORE INSERT ON hotel_shortlist_entries
WHEN (SELECT COUNT(*) FROM hotel_shortlist_entries WHERE shortlist_version_id=NEW.shortlist_version_id) >= 5
BEGIN SELECT RAISE(ABORT,'hotel shortlist candidate limit'); END;
CREATE TRIGGER hotel_list_assets_no_update BEFORE UPDATE ON hotel_list_assets BEGIN SELECT RAISE(ABORT,'hotel list assets are immutable'); END;
CREATE TRIGGER hotel_list_slices_no_update BEFORE UPDATE OF batch_id,asset_id,processing_version,sequence_no,y_start,y_end,pixel_width,pixel_height,overlap_top,overlap_bottom,source_hash,created_at ON hotel_list_slices BEGIN SELECT RAISE(ABORT,'hotel list slice coordinates are immutable'); END;
CREATE TRIGGER hotel_list_artifacts_no_update BEFORE UPDATE ON hotel_list_artifacts BEGIN SELECT RAISE(ABORT,'hotel list artifacts are immutable'); END;
CREATE TRIGGER hotel_list_observations_no_update BEFORE UPDATE ON hotel_list_card_observations BEGIN SELECT RAISE(ABORT,'hotel list observations are immutable'); END;
CREATE TRIGGER hotel_list_candidates_no_update BEFORE UPDATE ON hotel_list_candidates BEGIN SELECT RAISE(ABORT,'hotel list candidates are immutable'); END;
CREATE TRIGGER hotel_list_routes_no_update BEFORE UPDATE ON hotel_list_route_metrics BEGIN SELECT RAISE(ABORT,'hotel list routes are immutable'); END;
CREATE TRIGGER hotel_shortlist_versions_no_update BEFORE UPDATE ON hotel_shortlist_versions BEGIN SELECT RAISE(ABORT,'hotel shortlist versions are immutable'); END;
CREATE TRIGGER hotel_shortlist_entries_no_update BEFORE UPDATE ON hotel_shortlist_entries BEGIN SELECT RAISE(ABORT,'hotel shortlist entries are immutable'); END;
CREATE TRIGGER hotel_shortlist_confirmations_no_update BEFORE UPDATE ON hotel_shortlist_confirmations BEGIN SELECT RAISE(ABORT,'hotel shortlist confirmations are immutable'); END;
CREATE TRIGGER hotel_detail_links_no_update BEFORE UPDATE ON hotel_detail_links BEGIN SELECT RAISE(ABORT,'hotel detail links are immutable'); END;
"""

MIGRATION_8_SCHEMA = """
DROP TRIGGER knowledge_jobs_delete;
DROP TRIGGER knowledge_jobs_insert;
DROP VIEW knowledge_jobs;
DROP INDEX idx_jobs_available;
DROP INDEX idx_jobs_active_target;
ALTER TABLE jobs RENAME TO jobs_legacy_v6;
CREATE TABLE jobs (
    id TEXT PRIMARY KEY,
    target_kind TEXT NOT NULL CHECK(target_kind IN ('knowledge_item','audit_run','hotel_import','hotel_search_session','hotel_property','hotel_decision_run','hotel_list_batch')),
    target_id TEXT NOT NULL,
    job_type TEXT NOT NULL CHECK(job_type IN ('knowledge_ocr','knowledge_extract','knowledge_purge','trip_audit','hotel_ocr','hotel_extract','hotel_discover','hotel_evidence','hotel_decide','hotel_list_process','hotel_list_shortlist')),
    status TEXT NOT NULL CHECK(status IN ('queued','leased','succeeded','retry_wait','failed','cancelled')),
    attempt_count INTEGER NOT NULL CHECK(attempt_count >= 0),
    max_attempts INTEGER NOT NULL CHECK(max_attempts > 0),
    available_at TEXT NOT NULL,
    lease_owner TEXT,
    lease_expires_at TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK(cancel_requested IN (0,1)),
    error_code TEXT,
    error_message TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
INSERT INTO jobs SELECT * FROM jobs_legacy_v6;
CREATE INDEX idx_jobs_available ON jobs(status,available_at,created_at);
CREATE UNIQUE INDEX idx_jobs_active_target ON jobs(target_kind,target_id,job_type)
WHERE status IN ('queued','leased','retry_wait');
CREATE VIEW knowledge_jobs AS
SELECT id,target_id AS item_id,
       CASE job_type WHEN 'knowledge_ocr' THEN 'ocr' WHEN 'knowledge_extract' THEN 'extract' ELSE 'purge' END AS job_type,
       status,attempt_count,max_attempts,available_at,lease_owner,lease_expires_at,error_code,error_message,created_at,updated_at
FROM jobs WHERE target_kind='knowledge_item';
CREATE TRIGGER knowledge_jobs_delete INSTEAD OF DELETE ON knowledge_jobs
BEGIN DELETE FROM jobs WHERE id=OLD.id; END;
CREATE TRIGGER knowledge_jobs_insert INSTEAD OF INSERT ON knowledge_jobs
BEGIN
  INSERT INTO jobs(id,target_kind,target_id,job_type,status,attempt_count,max_attempts,available_at,lease_owner,lease_expires_at,error_code,error_message,created_at,updated_at)
  VALUES (NEW.id,'knowledge_item',NEW.item_id,
          CASE NEW.job_type WHEN 'ocr' THEN 'knowledge_ocr' WHEN 'extract' THEN 'knowledge_extract' ELSE 'knowledge_purge' END,
          NEW.status,NEW.attempt_count,NEW.max_attempts,NEW.available_at,NEW.lease_owner,NEW.lease_expires_at,NEW.error_code,NEW.error_message,NEW.created_at,NEW.updated_at);
END;
"""

MIGRATION_9_SCHEMA = """
CREATE TABLE readiness_runs (
    id TEXT PRIMARY KEY,
    trip_id TEXT NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
    trip_version_id TEXT NOT NULL REFERENCES trip_versions(id),
    trip_version_no INTEGER NOT NULL CHECK(trip_version_no > 0),
    plan_hash TEXT NOT NULL,
    source_audit_run_id TEXT REFERENCES audit_runs(id),
    producer_versions_json TEXT NOT NULL,
    config_snapshot TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('queued','running','ready','partial','failed','cancelled','stale')),
    idempotency_key_hash TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    previous_run_id TEXT REFERENCES readiness_runs(id),
    cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK(cancel_requested IN (0,1)),
    summary_json TEXT,
    error_code TEXT,
    error_message TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE(trip_id,idempotency_key_hash)
);
CREATE TABLE readiness_actions (
    id TEXT PRIMARY KEY,
    readiness_run_id TEXT NOT NULL REFERENCES readiness_runs(id) ON DELETE CASCADE,
    action_key TEXT NOT NULL,
    origin TEXT NOT NULL CHECK(origin IN ('system','user')),
    domain TEXT NOT NULL CHECK(domain IN ('audit','restaurant','ticket','manual')),
    action_type TEXT NOT NULL CHECK(action_type IN ('reservation','ticket_purchase','identity_prepare','requirement_check','document_prepare','other')),
    target_kind TEXT NOT NULL,
    target_pointer TEXT NOT NULL,
    target_label TEXT NOT NULL,
    target_hash TEXT NOT NULL,
    title TEXT NOT NULL,
    description TEXT NOT NULL,
    severity TEXT NOT NULL CHECK(severity IN ('blocking','important','info')),
    official_open_at TEXT,
    official_deadline TEXT,
    suggested_check_at TEXT,
    deadline_kind TEXT NOT NULL CHECK(deadline_kind IN ('none','official','suggested')),
    trusted_url TEXT,
    materials_json TEXT NOT NULL,
    source_rule TEXT NOT NULL,
    source_rule_version TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(readiness_run_id,action_key)
);
CREATE TABLE readiness_action_evidence (
    id TEXT PRIMARY KEY,
    action_id TEXT NOT NULL REFERENCES readiness_actions(id) ON DELETE CASCADE,
    source_kind TEXT NOT NULL CHECK(source_kind IN ('audit_finding','audit_booking','audit_evidence','knowledge_claim','official_page','user')),
    source_ref TEXT NOT NULL,
    authority TEXT NOT NULL CHECK(authority IN ('official','professional','user_confirmed','knowledge','user')),
    title TEXT,
    excerpt TEXT,
    fact_snapshot_json TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    valid_until TEXT,
    content_hash TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE readiness_action_events (
    id TEXT PRIMARY KEY,
    action_id TEXT NOT NULL REFERENCES readiness_actions(id) ON DELETE CASCADE,
    event_type TEXT NOT NULL CHECK(event_type IN ('complete','dismiss','reopen')),
    actor TEXT NOT NULL DEFAULT 'local_user',
    note TEXT,
    idempotency_key_hash TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(action_id,idempotency_key_hash)
);
CREATE TABLE readiness_action_overrides (
    id TEXT PRIMARY KEY,
    action_id TEXT NOT NULL REFERENCES readiness_actions(id) ON DELETE CASCADE,
    patch_json TEXT NOT NULL,
    actor TEXT NOT NULL DEFAULT 'local_user',
    idempotency_key_hash TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(action_id,idempotency_key_hash)
);
CREATE TABLE readiness_producer_issues (
    id TEXT PRIMARY KEY,
    readiness_run_id TEXT NOT NULL REFERENCES readiness_runs(id) ON DELETE CASCADE,
    producer TEXT NOT NULL,
    target_pointer TEXT,
    code TEXT NOT NULL,
    details_json TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX idx_readiness_runs_trip_version_status ON readiness_runs(trip_id,trip_version_id,status,created_at DESC);
CREATE INDEX idx_readiness_actions_run ON readiness_actions(readiness_run_id,created_at);
CREATE INDEX idx_readiness_action_events_action_time ON readiness_action_events(action_id,created_at DESC);
CREATE INDEX idx_readiness_action_overrides_action_time ON readiness_action_overrides(action_id,created_at DESC);
CREATE INDEX idx_readiness_issues_run ON readiness_producer_issues(readiness_run_id,created_at);
CREATE TRIGGER readiness_actions_no_update BEFORE UPDATE ON readiness_actions BEGIN SELECT RAISE(ABORT,'readiness actions are immutable'); END;
CREATE TRIGGER readiness_action_evidence_no_update BEFORE UPDATE ON readiness_action_evidence BEGIN SELECT RAISE(ABORT,'readiness evidence is immutable'); END;
CREATE TRIGGER readiness_action_events_no_update BEFORE UPDATE ON readiness_action_events BEGIN SELECT RAISE(ABORT,'readiness events are immutable'); END;
CREATE TRIGGER readiness_action_overrides_no_update BEFORE UPDATE ON readiness_action_overrides BEGIN SELECT RAISE(ABORT,'readiness overrides are immutable'); END;
CREATE TRIGGER readiness_producer_issues_no_update BEFORE UPDATE ON readiness_producer_issues BEGIN SELECT RAISE(ABORT,'readiness issues are immutable'); END;
"""

MIGRATION_10_SCHEMA = """
DROP TRIGGER knowledge_jobs_delete;
DROP TRIGGER knowledge_jobs_insert;
DROP VIEW knowledge_jobs;
DROP INDEX idx_jobs_available;
DROP INDEX idx_jobs_active_target;
ALTER TABLE jobs RENAME TO jobs_legacy_v9;
CREATE TABLE jobs (
    id TEXT PRIMARY KEY,
    target_kind TEXT NOT NULL CHECK(target_kind IN ('knowledge_item','audit_run','hotel_import','hotel_search_session','hotel_property','hotel_decision_run','hotel_list_batch','readiness_run')),
    target_id TEXT NOT NULL,
    job_type TEXT NOT NULL CHECK(job_type IN ('knowledge_ocr','knowledge_extract','knowledge_purge','trip_audit','hotel_ocr','hotel_extract','hotel_discover','hotel_evidence','hotel_decide','hotel_list_process','hotel_list_shortlist','readiness_generate')),
    status TEXT NOT NULL CHECK(status IN ('queued','leased','succeeded','retry_wait','failed','cancelled')),
    attempt_count INTEGER NOT NULL CHECK(attempt_count >= 0),
    max_attempts INTEGER NOT NULL CHECK(max_attempts > 0),
    available_at TEXT NOT NULL,
    lease_owner TEXT,
    lease_expires_at TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK(cancel_requested IN (0,1)),
    error_code TEXT,
    error_message TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
INSERT INTO jobs SELECT * FROM jobs_legacy_v9;
CREATE INDEX idx_jobs_available ON jobs(status,available_at,created_at);
CREATE UNIQUE INDEX idx_jobs_active_target ON jobs(target_kind,target_id,job_type)
WHERE status IN ('queued','leased','retry_wait');
CREATE VIEW knowledge_jobs AS
SELECT id,target_id AS item_id,
       CASE job_type WHEN 'knowledge_ocr' THEN 'ocr' WHEN 'knowledge_extract' THEN 'extract' ELSE 'purge' END AS job_type,
       status,attempt_count,max_attempts,available_at,lease_owner,lease_expires_at,error_code,error_message,created_at,updated_at
FROM jobs WHERE target_kind='knowledge_item';
CREATE TRIGGER knowledge_jobs_delete INSTEAD OF DELETE ON knowledge_jobs
BEGIN DELETE FROM jobs WHERE id=OLD.id; END;
CREATE TRIGGER knowledge_jobs_insert INSTEAD OF INSERT ON knowledge_jobs
BEGIN
  INSERT INTO jobs(id,target_kind,target_id,job_type,status,attempt_count,max_attempts,available_at,lease_owner,lease_expires_at,error_code,error_message,created_at,updated_at)
  VALUES (NEW.id,'knowledge_item',NEW.item_id,
          CASE NEW.job_type WHEN 'ocr' THEN 'knowledge_ocr' WHEN 'extract' THEN 'knowledge_extract' ELSE 'knowledge_purge' END,
          NEW.status,NEW.attempt_count,NEW.max_attempts,NEW.available_at,NEW.lease_owner,NEW.lease_expires_at,NEW.error_code,NEW.error_message,NEW.created_at,NEW.updated_at);
END;
"""

MIGRATION_11_SCHEMA = """
CREATE TABLE restaurant_runs (
    id TEXT PRIMARY KEY,
    trip_id TEXT NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
    trip_version_id TEXT NOT NULL REFERENCES trip_versions(id),
    trip_version_no INTEGER NOT NULL CHECK(trip_version_no > 0),
    plan_hash TEXT NOT NULL,
    preferences_json TEXT NOT NULL,
    knowledge_snapshot_json TEXT NOT NULL,
    config_snapshot TEXT NOT NULL,
    provider_budget_json TEXT NOT NULL,
    rules_version TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('queued','running','ready','partial','failed','cancelled','stale')),
    idempotency_key_hash TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    previous_run_id TEXT REFERENCES restaurant_runs(id),
    cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK(cancel_requested IN (0,1)),
    summary_json TEXT,
    error_code TEXT,
    error_message TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE(trip_id,idempotency_key_hash)
);
CREATE TABLE restaurant_candidates (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES restaurant_runs(id) ON DELETE CASCADE,
    logical_key TEXT NOT NULL,
    display_name TEXT NOT NULL,
    normalized_name TEXT NOT NULL,
    city TEXT NOT NULL,
    source_kind TEXT NOT NULL CHECK(source_kind IN ('knowledge','planner_meal')),
    source_ref TEXT NOT NULL,
    knowledge_entity_id TEXT REFERENCES knowledge_entities(id),
    planner_pointer TEXT,
    property_id TEXT,
    amap_poi_id TEXT,
    resolution_status TEXT NOT NULL CHECK(resolution_status IN ('unresolved','resolved','review_required','rejected')),
    knowledge_signals_json TEXT NOT NULL,
    dynamic_status TEXT NOT NULL CHECK(dynamic_status IN ('confirmed_open','confirmed_closed','unknown','conflict')),
    reservation_status TEXT NOT NULL CHECK(reservation_status IN ('required','not_required','unknown','conflict')),
    address TEXT,
    location_json TEXT,
    tel TEXT,
    eligibility TEXT NOT NULL CHECK(eligibility IN ('eligible','route_unknown','property_unknown','excluded')),
    reasons_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(run_id,logical_key)
);
CREATE TABLE restaurant_candidate_evidence (
    id TEXT PRIMARY KEY,
    candidate_id TEXT NOT NULL REFERENCES restaurant_candidates(id) ON DELETE CASCADE,
    predicate TEXT NOT NULL,
    value_json TEXT NOT NULL,
    claim_id TEXT,
    evidence_snapshot_json TEXT NOT NULL,
    confirmed_at TEXT,
    valid_until TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE restaurant_route_metrics (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES restaurant_runs(id) ON DELETE CASCADE,
    candidate_id TEXT NOT NULL REFERENCES restaurant_candidates(id) ON DELETE CASCADE,
    day_pointer TEXT NOT NULL,
    meal_segment TEXT NOT NULL CHECK(meal_segment IN ('lunch','dinner','unspecified')),
    origin_ref TEXT NOT NULL,
    destination_ref TEXT NOT NULL,
    origin_to_restaurant_seconds INTEGER,
    restaurant_to_destination_seconds INTEGER,
    origin_to_destination_seconds INTEGER,
    detour_seconds INTEGER,
    status TEXT NOT NULL CHECK(status IN ('complete','unknown','failed')),
    source_ref TEXT NOT NULL,
    captured_at TEXT NOT NULL
);
CREATE TABLE restaurant_anchors (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES restaurant_runs(id) ON DELETE CASCADE,
    candidate_id TEXT NOT NULL REFERENCES restaurant_candidates(id),
    day_pointer TEXT NOT NULL,
    meal_segment TEXT NOT NULL CHECK(meal_segment IN ('lunch','dinner','unspecified')),
    slot TEXT NOT NULL CHECK(slot IN ('anchor_1','anchor_2','anchor_3','unselected')),
    route_metric_id TEXT REFERENCES restaurant_route_metrics(id),
    detour_seconds INTEGER NOT NULL CHECK(detour_seconds >= 0),
    reason TEXT NOT NULL,
    risk_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(run_id,slot), UNIQUE(run_id,day_pointer), UNIQUE(run_id,candidate_id)
);
CREATE TABLE restaurant_dining_areas (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES restaurant_runs(id) ON DELETE CASCADE,
    day_pointer TEXT NOT NULL,
    kind TEXT NOT NULL CHECK(kind IN ('midday','evening','fallback')),
    center_json TEXT NOT NULL,
    radius_meters INTEGER NOT NULL CHECK(radius_meters > 0),
    label TEXT NOT NULL,
    anchor_poi TEXT,
    nearby_poi_count INTEGER NOT NULL CHECK(nearby_poi_count >= 0),
    knowledge_match_count INTEGER NOT NULL CHECK(knowledge_match_count >= 0),
    source_refs_json TEXT NOT NULL,
    applies_to TEXT NOT NULL,
    risks_json TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(run_id,day_pointer,kind)
);
CREATE TABLE restaurant_choice_events (
    id TEXT PRIMARY KEY,
    anchor_id TEXT NOT NULL REFERENCES restaurant_anchors(id) ON DELETE CASCADE,
    event_type TEXT NOT NULL CHECK(event_type IN ('accept','dismiss','reopen')),
    actor TEXT NOT NULL DEFAULT 'local_user',
    note TEXT,
    idempotency_key_hash TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    created_at TEXT NOT NULL,
    UNIQUE(anchor_id,idempotency_key_hash)
);
CREATE TABLE restaurant_source_attempts (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES restaurant_runs(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    purpose TEXT NOT NULL,
    target_ref TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('succeeded','not_configured','not_found','timeout','rejected','rate_limited','failed')),
    attempt_no INTEGER NOT NULL CHECK(attempt_no > 0),
    error_code TEXT,
    error_message TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE TABLE restaurant_review_issues (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES restaurant_runs(id) ON DELETE CASCADE,
    target_kind TEXT NOT NULL CHECK(target_kind IN ('property_match','dynamic_conflict','dietary_conflict')),
    target_ref TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('open','resolved','dismissed')),
    details_json TEXT NOT NULL,
    resolution_json TEXT,
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    updated_at TEXT NOT NULL
);
CREATE INDEX idx_restaurant_runs_trip_version ON restaurant_runs(trip_id,trip_version_id,status,created_at DESC);
CREATE INDEX idx_restaurant_candidates_run ON restaurant_candidates(run_id,eligibility,logical_key);
CREATE INDEX idx_restaurant_routes_run ON restaurant_route_metrics(run_id,candidate_id,day_pointer,meal_segment);
CREATE INDEX idx_restaurant_anchors_run ON restaurant_anchors(run_id,day_pointer,slot);
CREATE INDEX idx_restaurant_areas_run ON restaurant_dining_areas(run_id,day_pointer,kind);
CREATE INDEX idx_restaurant_issues_run ON restaurant_review_issues(run_id,status,target_kind);
CREATE TRIGGER restaurant_candidates_no_update BEFORE UPDATE ON restaurant_candidates BEGIN SELECT RAISE(ABORT,'restaurant candidates are immutable'); END;
CREATE TRIGGER restaurant_candidate_evidence_no_update BEFORE UPDATE ON restaurant_candidate_evidence BEGIN SELECT RAISE(ABORT,'restaurant evidence is immutable'); END;
CREATE TRIGGER restaurant_routes_no_update BEFORE UPDATE ON restaurant_route_metrics BEGIN SELECT RAISE(ABORT,'restaurant routes are immutable'); END;
CREATE TRIGGER restaurant_anchors_no_update BEFORE UPDATE ON restaurant_anchors BEGIN SELECT RAISE(ABORT,'restaurant anchors are immutable'); END;
CREATE TRIGGER restaurant_areas_no_update BEFORE UPDATE ON restaurant_dining_areas BEGIN SELECT RAISE(ABORT,'restaurant areas are immutable'); END;
CREATE TRIGGER restaurant_choice_events_no_update BEFORE UPDATE ON restaurant_choice_events BEGIN SELECT RAISE(ABORT,'restaurant choice events are immutable'); END;
CREATE TRIGGER restaurant_source_attempts_no_update BEFORE UPDATE ON restaurant_source_attempts BEGIN SELECT RAISE(ABORT,'restaurant source attempts are immutable'); END;
CREATE TRIGGER restaurant_anchor_limit BEFORE INSERT ON restaurant_anchors WHEN (SELECT COUNT(*) FROM restaurant_anchors WHERE run_id=NEW.run_id) >= 3 BEGIN SELECT RAISE(ABORT,'restaurant anchor limit'); END;
CREATE TRIGGER restaurant_issue_target_no_update BEFORE UPDATE OF run_id,target_kind,target_ref,created_at ON restaurant_review_issues BEGIN SELECT RAISE(ABORT,'restaurant issue identity is immutable'); END;
"""

MIGRATION_12_SCHEMA = """
DROP TRIGGER knowledge_jobs_delete;
DROP TRIGGER knowledge_jobs_insert;
DROP VIEW knowledge_jobs;
DROP INDEX idx_jobs_available;
DROP INDEX idx_jobs_active_target;
ALTER TABLE jobs RENAME TO jobs_legacy_v11;
CREATE TABLE jobs (
    id TEXT PRIMARY KEY,
    target_kind TEXT NOT NULL CHECK(target_kind IN ('knowledge_item','audit_run','hotel_import','hotel_search_session','hotel_property','hotel_decision_run','hotel_list_batch','readiness_run','restaurant_run')),
    target_id TEXT NOT NULL,
    job_type TEXT NOT NULL CHECK(job_type IN ('knowledge_ocr','knowledge_extract','knowledge_purge','trip_audit','hotel_ocr','hotel_extract','hotel_discover','hotel_evidence','hotel_decide','hotel_list_process','hotel_list_shortlist','readiness_generate','restaurant_research')),
    status TEXT NOT NULL CHECK(status IN ('queued','leased','succeeded','retry_wait','failed','cancelled')),
    attempt_count INTEGER NOT NULL CHECK(attempt_count >= 0),
    max_attempts INTEGER NOT NULL CHECK(max_attempts > 0),
    available_at TEXT NOT NULL,
    lease_owner TEXT,
    lease_expires_at TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK(cancel_requested IN (0,1)),
    error_code TEXT,
    error_message TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
INSERT INTO jobs SELECT * FROM jobs_legacy_v11;
CREATE INDEX idx_jobs_available ON jobs(status,available_at,created_at);
CREATE UNIQUE INDEX idx_jobs_active_target ON jobs(target_kind,target_id,job_type) WHERE status IN ('queued','leased','retry_wait');
CREATE VIEW knowledge_jobs AS SELECT id,target_id AS item_id,
       CASE job_type WHEN 'knowledge_ocr' THEN 'ocr' WHEN 'knowledge_extract' THEN 'extract' ELSE 'purge' END AS job_type,
       status,attempt_count,max_attempts,available_at,lease_owner,lease_expires_at,error_code,error_message,created_at,updated_at
FROM jobs WHERE target_kind='knowledge_item';
CREATE TRIGGER knowledge_jobs_delete INSTEAD OF DELETE ON knowledge_jobs BEGIN DELETE FROM jobs WHERE id=OLD.id; END;
CREATE TRIGGER knowledge_jobs_insert INSTEAD OF INSERT ON knowledge_jobs BEGIN
  INSERT INTO jobs(id,target_kind,target_id,job_type,status,attempt_count,max_attempts,available_at,lease_owner,lease_expires_at,error_code,error_message,created_at,updated_at)
  VALUES (NEW.id,'knowledge_item',NEW.item_id,CASE NEW.job_type WHEN 'ocr' THEN 'knowledge_ocr' WHEN 'extract' THEN 'knowledge_extract' ELSE 'knowledge_purge' END,
          NEW.status,NEW.attempt_count,NEW.max_attempts,NEW.available_at,NEW.lease_owner,NEW.lease_expires_at,NEW.error_code,NEW.error_message,NEW.created_at,NEW.updated_at);
END;
"""

MIGRATION_13_SCHEMA = """
CREATE TABLE ticket_runs (
    id TEXT PRIMARY KEY,
    trip_id TEXT NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
    trip_version_id TEXT NOT NULL REFERENCES trip_versions(id),
    trip_version_no INTEGER NOT NULL CHECK(trip_version_no > 0),
    plan_hash TEXT NOT NULL,
    audit_run_id TEXT REFERENCES audit_runs(id),
    config_snapshot TEXT NOT NULL,
    provider_budget_json TEXT NOT NULL,
    extractor_version TEXT NOT NULL,
    rules_version TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('queued','running','review_required','ready','partial','failed','cancelled','stale')),
    idempotency_key_hash TEXT NOT NULL,
    request_hash TEXT NOT NULL,
    cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK(cancel_requested IN (0,1)),
    summary_json TEXT,
    error_code TEXT,
    error_message TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT,
    updated_at TEXT NOT NULL,
    UNIQUE(trip_id,idempotency_key_hash)
);
CREATE TABLE ticket_items (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES ticket_runs(id) ON DELETE CASCADE,
    target_pointer TEXT NOT NULL,
    target_label TEXT NOT NULL CHECK(length(target_label) BETWEEN 1 AND 200),
    target_hash TEXT NOT NULL,
    visit_date TEXT NOT NULL,
    requirement TEXT NOT NULL CHECK(requirement IN ('not_required','free_reservation','timed_reservation','paid_ticket','on_site','unknown','conflict')),
    real_name_status TEXT NOT NULL CHECK(real_name_status IN ('required','not_required','unknown','conflict')),
    release_rule_json TEXT NOT NULL,
    official_open_at TEXT,
    official_deadline TEXT,
    suggested_check_at TEXT,
    official_url TEXT,
    materials_json TEXT NOT NULL,
    ticket_price_text TEXT,
    rule_text TEXT,
    status TEXT NOT NULL CHECK(status IN ('confirmed','unknown','conflict','unavailable')),
    checked_at TEXT NOT NULL,
    valid_until TEXT,
    item_version INTEGER NOT NULL CHECK(item_version > 0),
    UNIQUE(run_id,target_pointer,item_version)
);
CREATE UNIQUE INDEX idx_ticket_items_run_target_current ON ticket_items(run_id,target_pointer,item_version DESC);
CREATE TABLE ticket_evidence (
    id TEXT PRIMARY KEY,
    item_id TEXT NOT NULL REFERENCES ticket_items(id) ON DELETE CASCADE,
    source_kind TEXT NOT NULL CHECK(source_kind IN ('official','user_confirmed','professional','knowledge','audit')),
    authority TEXT NOT NULL CHECK(authority IN ('official','user_confirmed','professional','knowledge')),
    source_ref TEXT NOT NULL CHECK(length(source_ref) BETWEEN 1 AND 500),
    source_url TEXT,
    title TEXT,
    excerpt TEXT CHECK(excerpt IS NULL OR length(excerpt) <= 2000),
    fact_json TEXT NOT NULL,
    captured_at TEXT NOT NULL,
    valid_until TEXT,
    content_hash TEXT NOT NULL,
    is_stale INTEGER NOT NULL DEFAULT 0 CHECK(is_stale IN (0,1))
);
CREATE TABLE ticket_rule_candidates (
    id TEXT PRIMARY KEY,
    item_id TEXT NOT NULL REFERENCES ticket_items(id) ON DELETE CASCADE,
    source_kind TEXT NOT NULL CHECK(source_kind IN ('official','user_confirmed','professional','knowledge','audit')),
    candidate_json TEXT NOT NULL,
    evidence_spans_json TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('candidate','accepted','rejected','conflict')),
    rejection_reason TEXT,
    created_at TEXT NOT NULL
);
CREATE TABLE ticket_source_attempts (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES ticket_runs(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    purpose TEXT NOT NULL,
    target_pointer TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('succeeded','not_configured','not_found','timeout','rejected','rate_limited','failed')),
    attempt_no INTEGER NOT NULL CHECK(attempt_no > 0),
    error_code TEXT,
    error_message TEXT,
    started_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE TABLE ticket_review_issues (
    id TEXT PRIMARY KEY,
    run_id TEXT NOT NULL REFERENCES ticket_runs(id) ON DELETE CASCADE,
    item_id TEXT REFERENCES ticket_items(id) ON DELETE SET NULL,
    target_pointer TEXT,
    kind TEXT NOT NULL CHECK(kind IN ('identity','requirement_conflict','release_rule_conflict','evidence_invalid','official_source_missing')),
    status TEXT NOT NULL CHECK(status IN ('open','resolved','rejected')),
    details_json TEXT NOT NULL,
    resolution_json TEXT,
    created_at TEXT NOT NULL,
    resolved_at TEXT
);
CREATE TABLE ticket_user_evidence (
    id TEXT PRIMARY KEY,
    item_id TEXT NOT NULL REFERENCES ticket_items(id) ON DELETE CASCADE,
    source_url TEXT,
    user_text TEXT NOT NULL CHECK(length(user_text) BETWEEN 1 AND 10000),
    selected_target TEXT NOT NULL,
    content_hash TEXT NOT NULL,
    created_at TEXT NOT NULL
);
CREATE INDEX idx_ticket_runs_trip_created ON ticket_runs(trip_id,created_at DESC);
CREATE INDEX idx_ticket_runs_status ON ticket_runs(status,created_at);
CREATE INDEX idx_ticket_items_run ON ticket_items(run_id,target_pointer,item_version DESC);
CREATE INDEX idx_ticket_evidence_item ON ticket_evidence(item_id,captured_at DESC);
CREATE INDEX idx_ticket_source_attempts_run ON ticket_source_attempts(run_id,started_at);
CREATE INDEX idx_ticket_issues_run ON ticket_review_issues(run_id,status,created_at);
CREATE INDEX idx_ticket_user_evidence_item ON ticket_user_evidence(item_id,created_at);
CREATE TRIGGER ticket_items_no_update BEFORE UPDATE ON ticket_items BEGIN SELECT RAISE(ABORT,'ticket items are immutable'); END;
CREATE TRIGGER ticket_evidence_no_update BEFORE UPDATE ON ticket_evidence BEGIN SELECT RAISE(ABORT,'ticket evidence is immutable'); END;
CREATE TRIGGER ticket_rule_candidates_no_update BEFORE UPDATE ON ticket_rule_candidates BEGIN SELECT RAISE(ABORT,'ticket candidates are immutable'); END;
CREATE TRIGGER ticket_source_attempts_no_update BEFORE UPDATE ON ticket_source_attempts BEGIN SELECT RAISE(ABORT,'ticket source attempts are immutable'); END;
CREATE TRIGGER ticket_user_evidence_no_update BEFORE UPDATE ON ticket_user_evidence BEGIN SELECT RAISE(ABORT,'ticket user evidence is immutable'); END;
CREATE TRIGGER ticket_issue_identity_no_update BEFORE UPDATE OF run_id,item_id,target_pointer,kind,created_at ON ticket_review_issues BEGIN SELECT RAISE(ABORT,'ticket issue identity is immutable'); END;
"""

MIGRATION_14_SCHEMA = """
DROP TRIGGER knowledge_jobs_delete;
DROP TRIGGER knowledge_jobs_insert;
DROP VIEW knowledge_jobs;
DROP INDEX idx_jobs_available;
DROP INDEX idx_jobs_active_target;
ALTER TABLE jobs RENAME TO jobs_legacy_v13;
CREATE TABLE jobs (
    id TEXT PRIMARY KEY,
    target_kind TEXT NOT NULL CHECK(target_kind IN ('knowledge_item','audit_run','hotel_import','hotel_search_session','hotel_property','hotel_decision_run','hotel_list_batch','readiness_run','restaurant_run','ticket_run')),
    target_id TEXT NOT NULL,
    job_type TEXT NOT NULL CHECK(job_type IN ('knowledge_ocr','knowledge_extract','knowledge_purge','trip_audit','hotel_ocr','hotel_extract','hotel_discover','hotel_evidence','hotel_decide','hotel_list_process','hotel_list_shortlist','readiness_generate','restaurant_research','ticket_research')),
    status TEXT NOT NULL CHECK(status IN ('queued','leased','succeeded','retry_wait','failed','cancelled')),
    attempt_count INTEGER NOT NULL CHECK(attempt_count >= 0),
    max_attempts INTEGER NOT NULL CHECK(max_attempts > 0),
    available_at TEXT NOT NULL,
    lease_owner TEXT,
    lease_expires_at TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK(cancel_requested IN (0,1)),
    error_code TEXT,
    error_message TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
INSERT INTO jobs SELECT * FROM jobs_legacy_v13;
CREATE INDEX idx_jobs_available ON jobs(status,available_at,created_at);
CREATE UNIQUE INDEX idx_jobs_active_target ON jobs(target_kind,target_id,job_type) WHERE status IN ('queued','leased','retry_wait');
CREATE VIEW knowledge_jobs AS SELECT id,target_id AS item_id,
       CASE job_type WHEN 'knowledge_ocr' THEN 'ocr' WHEN 'knowledge_extract' THEN 'extract' ELSE 'purge' END AS job_type,
       status,attempt_count,max_attempts,available_at,lease_owner,lease_expires_at,error_code,error_message,created_at,updated_at
FROM jobs WHERE target_kind='knowledge_item';
CREATE TRIGGER knowledge_jobs_delete INSTEAD OF DELETE ON knowledge_jobs BEGIN DELETE FROM jobs WHERE id=OLD.id; END;
CREATE TRIGGER knowledge_jobs_insert INSTEAD OF INSERT ON knowledge_jobs BEGIN
  INSERT INTO jobs(id,target_kind,target_id,job_type,status,attempt_count,max_attempts,available_at,lease_owner,lease_expires_at,error_code,error_message,created_at,updated_at)
  VALUES (NEW.id,'knowledge_item',NEW.item_id,CASE NEW.job_type WHEN 'ocr' THEN 'knowledge_ocr' WHEN 'extract' THEN 'knowledge_extract' ELSE 'knowledge_purge' END,
          NEW.status,NEW.attempt_count,NEW.max_attempts,NEW.available_at,NEW.lease_owner,NEW.lease_expires_at,NEW.error_message,NEW.error_code,NEW.created_at,NEW.updated_at);
END;
"""

MIGRATION_15_SCHEMA = """
ALTER TABLE hotel_list_batches ADD COLUMN name_confirmation_hash TEXT;
ALTER TABLE hotel_list_batches ADD COLUMN upload_idempotency_key_hash TEXT;
ALTER TABLE hotel_list_batches ADD COLUMN upload_request_hash TEXT;
CREATE UNIQUE INDEX idx_hotel_list_batch_upload_idempotency ON hotel_list_batches(session_id,upload_idempotency_key_hash) WHERE upload_idempotency_key_hash IS NOT NULL;
"""

MIGRATION_16_SCHEMA = """
ALTER TABLE hotel_list_batches ADD COLUMN enrichment_digest TEXT;
ALTER TABLE hotel_list_batches ADD COLUMN enrichment_job_id TEXT;
CREATE INDEX idx_hotel_list_batch_enrichment_digest ON hotel_list_batches(id,enrichment_digest);
"""

MIGRATION_17_SCHEMA = """
DROP INDEX idx_jobs_active_target;
CREATE UNIQUE INDEX idx_jobs_active_target ON jobs(target_kind,target_id,job_type)
WHERE status IN ('queued','leased','retry_wait') AND cancel_requested=0;
"""

MIGRATION_18_SCHEMA = """
-- SQLite CHECK constraints require a table rebuild.  Copy every existing
-- shared job before adding the finalization type; no parallel queue is made.
DROP TRIGGER knowledge_jobs_delete;
DROP TRIGGER knowledge_jobs_insert;
DROP VIEW knowledge_jobs;
DROP INDEX idx_jobs_available;
DROP INDEX idx_jobs_active_target;
ALTER TABLE jobs RENAME TO jobs_legacy_v17;
CREATE TABLE jobs (
    id TEXT PRIMARY KEY,
    target_kind TEXT NOT NULL CHECK(target_kind IN ('knowledge_item','audit_run','hotel_import','hotel_search_session','hotel_property','hotel_decision_run','hotel_list_batch','readiness_run','restaurant_run','ticket_run')),
    target_id TEXT NOT NULL,
    job_type TEXT NOT NULL CHECK(job_type IN ('knowledge_ocr','knowledge_extract','knowledge_purge','trip_audit','hotel_ocr','hotel_extract','hotel_discover','hotel_evidence','hotel_decide','hotel_list_process','hotel_list_shortlist','hotel_itinerary_finalize','readiness_generate','restaurant_research','ticket_research')),
    status TEXT NOT NULL CHECK(status IN ('queued','leased','succeeded','retry_wait','failed','cancelled')),
    attempt_count INTEGER NOT NULL CHECK(attempt_count >= 0),
    max_attempts INTEGER NOT NULL CHECK(max_attempts > 0),
    available_at TEXT NOT NULL,
    lease_owner TEXT,
    lease_expires_at TEXT,
    cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK(cancel_requested IN (0,1)),
    error_code TEXT,
    error_message TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
INSERT INTO jobs SELECT * FROM jobs_legacy_v17;
CREATE INDEX idx_jobs_available ON jobs(status,available_at,created_at);
CREATE UNIQUE INDEX idx_jobs_active_target ON jobs(target_kind,target_id,job_type)
WHERE status IN ('queued','leased','retry_wait') AND cancel_requested=0;
CREATE VIEW knowledge_jobs AS SELECT id,target_id AS item_id,
       CASE job_type WHEN 'knowledge_ocr' THEN 'ocr' WHEN 'knowledge_extract' THEN 'extract' ELSE 'purge' END AS job_type,
       status,attempt_count,max_attempts,available_at,lease_owner,lease_expires_at,error_code,error_message,created_at,updated_at
FROM jobs WHERE target_kind='knowledge_item';
CREATE TRIGGER knowledge_jobs_delete INSTEAD OF DELETE ON knowledge_jobs BEGIN DELETE FROM jobs WHERE id=OLD.id; END;
CREATE TRIGGER knowledge_jobs_insert INSTEAD OF INSERT ON knowledge_jobs BEGIN
  INSERT INTO jobs(id,target_kind,target_id,job_type,status,attempt_count,max_attempts,available_at,lease_owner,lease_expires_at,error_code,error_message,created_at,updated_at)
  VALUES (NEW.id,'knowledge_item',NEW.item_id,CASE NEW.job_type WHEN 'ocr' THEN 'knowledge_ocr' WHEN 'extract' THEN 'knowledge_extract' ELSE 'knowledge_purge' END,
          NEW.status,NEW.attempt_count,NEW.max_attempts,NEW.available_at,NEW.lease_owner,NEW.lease_expires_at,NEW.error_message,NEW.error_code,NEW.created_at,NEW.updated_at);
END;
DROP TRIGGER hotel_shortlist_confirmations_no_update;
ALTER TABLE hotel_shortlist_confirmations ADD COLUMN selected_candidate_id TEXT REFERENCES hotel_list_candidates(id);
ALTER TABLE hotel_shortlist_confirmations ADD COLUMN result_trip_version_id TEXT REFERENCES trip_versions(id);
ALTER TABLE hotel_shortlist_confirmations ADD COLUMN finalization_job_id TEXT REFERENCES jobs(id);
ALTER TABLE hotel_shortlist_confirmations ADD COLUMN finalization_idempotency_key_hash TEXT;
ALTER TABLE hotel_shortlist_confirmations ADD COLUMN finalization_request_hash TEXT;
ALTER TABLE hotel_shortlist_confirmations ADD COLUMN finalization_status TEXT CHECK(finalization_status IS NULL OR finalization_status IN ('waiting','processing','succeeded','failed'));
ALTER TABLE hotel_shortlist_confirmations ADD COLUMN finalization_error_code TEXT;
CREATE UNIQUE INDEX idx_hotel_shortlist_confirmation_final_key
  ON hotel_shortlist_confirmations(shortlist_version_id,finalization_idempotency_key_hash)
  WHERE finalization_idempotency_key_hash IS NOT NULL;
CREATE TRIGGER hotel_shortlist_confirmations_identity_no_update
BEFORE UPDATE OF id,shortlist_version_id,idempotency_key_hash,request_hash,actor,created_at
ON hotel_shortlist_confirmations
BEGIN SELECT RAISE(ABORT,'hotel shortlist confirmation identity is immutable'); END;
"""

MIGRATION_19_SCHEMA = """
ALTER TABLE hotel_shortlist_confirmations ADD COLUMN finalization_summary_json TEXT;
ALTER TABLE trip_versions ADD COLUMN created_by_job_id TEXT REFERENCES jobs(id);
CREATE UNIQUE INDEX idx_trip_versions_created_by_job ON trip_versions(created_by_job_id)
WHERE created_by_job_id IS NOT NULL;
"""

MIGRATION_20_SCHEMA = """
-- Trusted planning provenance is separate from audit failures.  Existing
-- trip versions remain explicitly identifiable as legacy and are never given
-- fabricated provider evidence.
CREATE TABLE planning_runs (
    id TEXT PRIMARY KEY,
    city TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('running','success','partial','failed')),
    call_budget INTEGER NOT NULL CHECK(call_budget >= 0),
    calls_used INTEGER NOT NULL CHECK(calls_used >= 0 AND calls_used <= call_budget),
    request_hash TEXT NOT NULL,
    request_summary_json TEXT NOT NULL,
    trip_id TEXT REFERENCES trips(id) ON DELETE SET NULL,
    trip_version_id TEXT REFERENCES trip_versions(id) ON DELETE SET NULL,
    summary_json TEXT,
    error_code TEXT,
    created_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT
);
CREATE INDEX idx_planning_runs_trip_created ON planning_runs(trip_id, created_at DESC);
CREATE INDEX idx_planning_runs_status_created ON planning_runs(status, created_at DESC);
CREATE TABLE planning_source_attempts (
    id TEXT PRIMARY KEY,
    planning_run_id TEXT NOT NULL REFERENCES planning_runs(id) ON DELETE CASCADE,
    provider TEXT NOT NULL,
    purpose TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('success','partial','unavailable','failed')),
    source_ref TEXT,
    captured_at TEXT NOT NULL,
    call_budget INTEGER NOT NULL CHECK(call_budget >= 0),
    calls_used INTEGER NOT NULL CHECK(calls_used >= 0 AND calls_used <= call_budget),
    data_json TEXT,
    error_code TEXT,
    attempt_no INTEGER NOT NULL CHECK(attempt_no > 0),
    started_at TEXT NOT NULL,
    finished_at TEXT
);
CREATE INDEX idx_planning_source_attempts_run ON planning_source_attempts(planning_run_id, attempt_no, id);
ALTER TABLE trip_versions ADD COLUMN generation_source TEXT NOT NULL DEFAULT 'legacy'
    CHECK(generation_source IN ('legacy','planning'));
ALTER TABLE trip_versions ADD COLUMN planning_run_id TEXT REFERENCES planning_runs(id);
CREATE INDEX idx_trip_versions_planning_run ON trip_versions(planning_run_id);
"""

MIGRATION_21_SCHEMA = """
-- Planning knowledge is immutable run provenance.  The bounded input
-- snapshot keeps considered claim ids and the typed prompt projection;
-- separate refs are written only after a successful plan is bound to a
-- TripVersion.  Claim ids intentionally have no foreign key: recycling or
-- purging inbox material must not rewrite historical planning evidence.
CREATE TABLE planning_knowledge_snapshots (
    planning_run_id TEXT PRIMARY KEY REFERENCES planning_runs(id) ON DELETE CASCADE,
    city TEXT NOT NULL,
    context_json TEXT NOT NULL,
    considered_claim_ids_json TEXT NOT NULL,
    claim_count INTEGER NOT NULL CHECK(claim_count >= 0),
    created_at TEXT NOT NULL
);
CREATE TABLE planning_knowledge_refs (
    id TEXT PRIMARY KEY,
    planning_run_id TEXT NOT NULL REFERENCES planning_runs(id) ON DELETE CASCADE,
    claim_id TEXT NOT NULL,
    entity_type TEXT NOT NULL CHECK(entity_type IN ('restaurant','attraction','itinerary_tip')),
    entity_id TEXT NOT NULL,
    entity_name TEXT NOT NULL,
    predicate TEXT NOT NULL,
    evidence_text TEXT NOT NULL,
    source_url TEXT,
    target_pointer TEXT NOT NULL,
    usage TEXT NOT NULL CHECK(usage='used'),
    usage_basis TEXT NOT NULL CHECK(usage_basis IN ('used_fact','entity_recall')),
    created_at TEXT NOT NULL,
    UNIQUE(planning_run_id, claim_id, target_pointer)
);
CREATE INDEX idx_planning_knowledge_refs_run ON planning_knowledge_refs(planning_run_id, created_at, id);
CREATE INDEX idx_planning_knowledge_refs_claim ON planning_knowledge_refs(claim_id);
"""

MIGRATION_22_SCHEMA = """
-- Verified city cores are reusable map evidence, not model-generated facts.
-- A core is written only after a provider has returned a stable POI id and
-- coordinates.  Existing hotel sessions and areas do not reference this
-- cache, so upgrading an old database is additive and lossless.
CREATE TABLE hotel_city_cores (
    id TEXT PRIMARY KEY,
    city TEXT NOT NULL,
    name TEXT NOT NULL,
    amap_poi_id TEXT NOT NULL,
    longitude REAL NOT NULL CHECK(longitude >= -180 AND longitude <= 180),
    latitude REAL NOT NULL CHECK(latitude >= -90 AND latitude <= 90),
    source_kind TEXT NOT NULL CHECK(source_kind IN ('provider_verified','llm_verified')),
    source_ref TEXT NOT NULL,
    verified_at TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    UNIQUE(city, amap_poi_id),
    UNIQUE(city, name)
);
CREATE INDEX idx_hotel_city_cores_city ON hotel_city_cores(city, name, id);
"""

MIGRATION_23_SCHEMA = """
-- Strategy provenance is nullable for legacy list batches.  New thin batches
-- bind the user-accepted area strategy at upload time; shortlist versions
-- copy the same immutable value so retries and old workers cannot silently
-- publish under another strategy.
ALTER TABLE hotel_list_batches ADD COLUMN strategy_kind TEXT
    CHECK(strategy_kind IS NULL OR strategy_kind IN ('central_convenience','balanced','value_potential'));
ALTER TABLE hotel_list_batches ADD COLUMN strategy_area_id TEXT
    REFERENCES hotel_recommended_areas(id) ON DELETE SET NULL;
ALTER TABLE hotel_shortlist_versions ADD COLUMN strategy_kind TEXT
    CHECK(strategy_kind IS NULL OR strategy_kind IN ('central_convenience','balanced','value_potential'));
CREATE INDEX idx_hotel_list_batches_strategy
    ON hotel_list_batches(session_id,strategy_kind,created_at);
CREATE INDEX idx_hotel_shortlist_versions_strategy
    ON hotel_shortlist_versions(batch_id,strategy_kind,version);
"""

MIGRATION_24_SCHEMA = """
-- A stable installation identity is independent of hostnames and IP changes.
-- The UUID itself is generated once by ServerIdentityRepository after upgrade.
CREATE TABLE server_identity (
    id INTEGER PRIMARY KEY CHECK(id = 1),
    server_id TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);
"""

MIGRATION_25_SCHEMA = """
-- Mobile personal notebooks are append-only, whole-document backups.  The
-- payload is independent from immutable TripVersion/readiness/ticket facts.
CREATE TABLE mobile_notebook_backups (
    notebook_id TEXT NOT NULL CHECK(length(notebook_id)=36),
    trip_id TEXT NOT NULL REFERENCES trips(id) ON DELETE CASCADE,
    revision INTEGER NOT NULL CHECK(revision BETWEEN 1 AND 9007199254740991),
    server_id TEXT NOT NULL REFERENCES server_identity(server_id) ON DELETE RESTRICT,
    payload_json TEXT NOT NULL
        CHECK(length(CAST(payload_json AS BLOB)) <= 1048576),
    payload_sha256 TEXT NOT NULL
        CHECK(length(payload_sha256)=64 AND payload_sha256 NOT GLOB '*[^0-9a-f]*'),
    receipt_id TEXT NOT NULL UNIQUE,
    received_at TEXT NOT NULL,
    PRIMARY KEY(notebook_id,revision)
);
CREATE INDEX idx_mobile_notebook_backups_trip_notebook_revision
    ON mobile_notebook_backups(trip_id,notebook_id,revision DESC);
CREATE TRIGGER mobile_notebook_backups_bind_trip
BEFORE INSERT ON mobile_notebook_backups
WHEN EXISTS (
    SELECT 1 FROM mobile_notebook_backups existing
    WHERE existing.notebook_id=NEW.notebook_id AND existing.trip_id<>NEW.trip_id
)
BEGIN
    SELECT RAISE(ABORT,'notebook_id is already bound to another trip');
END;
CREATE TRIGGER mobile_notebook_backups_no_update
BEFORE UPDATE ON mobile_notebook_backups
BEGIN
    SELECT RAISE(ABORT,'mobile notebook backups are immutable');
END;
"""

MIGRATION_26_SCHEMA = """
-- Mobile inbox receipts outlive their polymorphic domain target so a retry
-- cannot recreate OCR work after the target has been recycled or purged.
CREATE TABLE mobile_inbox_receipts (
    draft_id TEXT PRIMARY KEY CHECK(length(draft_id)=36),
    server_id TEXT NOT NULL REFERENCES server_identity(server_id) ON DELETE RESTRICT,
    manifest_json TEXT NOT NULL CHECK(length(CAST(manifest_json AS BLOB)) <= 1048576),
    manifest_sha256 TEXT NOT NULL
        CHECK(length(manifest_sha256)=64 AND manifest_sha256 NOT GLOB '*[^0-9a-f]*'),
    receipt_id TEXT NOT NULL UNIQUE,
    purpose TEXT NOT NULL CHECK(purpose IN ('knowledge_text','knowledge_images','hotel_list')),
    target_kind TEXT NOT NULL CHECK(target_kind IN ('knowledge_item','hotel_list_batch')),
    target_id TEXT NOT NULL CHECK(length(target_id)=36),
    initial_job_id TEXT NOT NULL CHECK(length(initial_job_id)=36),
    received_at TEXT NOT NULL,
    CHECK((purpose IN ('knowledge_text','knowledge_images') AND target_kind='knowledge_item') OR
          (purpose='hotel_list' AND target_kind='hotel_list_batch'))
);
CREATE INDEX idx_mobile_inbox_receipts_received ON mobile_inbox_receipts(received_at DESC);
CREATE TRIGGER mobile_inbox_receipts_no_update
BEFORE UPDATE ON mobile_inbox_receipts
BEGIN
    SELECT RAISE(ABORT,'mobile inbox receipts are immutable');
END;
CREATE TRIGGER mobile_inbox_receipts_no_delete
BEFORE DELETE ON mobile_inbox_receipts
BEGIN
    SELECT RAISE(ABORT,'mobile inbox receipts are immutable');
END;
"""

MIGRATION_27_SCHEMA = """
CREATE TABLE planning_requests (
    id TEXT PRIMARY KEY,
    idempotency_key_hash TEXT NOT NULL UNIQUE
        CHECK(length(idempotency_key_hash)=64 AND idempotency_key_hash NOT GLOB '*[^0-9a-f]*'),
    request_hash TEXT NOT NULL
        CHECK(length(request_hash)=64 AND request_hash NOT GLOB '*[^0-9a-f]*'),
    request_summary_json TEXT NOT NULL,
    private_request_json TEXT
        CHECK(private_request_json IS NULL OR length(CAST(private_request_json AS BLOB)) <= 32768),
    job_id TEXT NOT NULL UNIQUE
        REFERENCES jobs(id) ON DELETE RESTRICT DEFERRABLE INITIALLY DEFERRED,
    planning_run_id TEXT UNIQUE REFERENCES planning_runs(id) ON DELETE SET NULL,
    trip_id TEXT REFERENCES trips(id) ON DELETE SET NULL,
    trip_version_id TEXT REFERENCES trip_versions(id) ON DELETE SET NULL,
    error_code TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    started_at TEXT,
    finished_at TEXT
);
"""

MIGRATIONS = (
    (1, MIGRATION_1),
    (2, MIGRATION_2),
    (3, MIGRATION_3_SCHEMA),
    (4, MIGRATION_4_SCHEMA),
    (5, MIGRATION_5_SCHEMA),
    (6, MIGRATION_6_SCHEMA),
    (7, MIGRATION_7_SCHEMA),
    (8, MIGRATION_8_SCHEMA),
    (9, MIGRATION_9_SCHEMA),
    (10, MIGRATION_10_SCHEMA),
    (11, MIGRATION_11_SCHEMA),
    (12, MIGRATION_12_SCHEMA),
    (13, MIGRATION_13_SCHEMA),
    (14, MIGRATION_14_SCHEMA),
    (15, MIGRATION_15_SCHEMA),
    (16, MIGRATION_16_SCHEMA),
    (17, MIGRATION_17_SCHEMA),
    (18, MIGRATION_18_SCHEMA),
    (19, MIGRATION_19_SCHEMA),
    (20, MIGRATION_20_SCHEMA),
    (21, MIGRATION_21_SCHEMA),
    (22, MIGRATION_22_SCHEMA),
    (23, MIGRATION_23_SCHEMA),
    (24, MIGRATION_24_SCHEMA),
    (25, MIGRATION_25_SCHEMA),
    (26, MIGRATION_26_SCHEMA),
    (27, MIGRATION_27_SCHEMA),
)
LATEST_SCHEMA_VERSION = MIGRATIONS[-1][0]


class DatabaseError(RuntimeError):
    pass


class CorruptDataError(DatabaseError):
    pass


class UnsupportedSchemaError(DatabaseError):
    pass


class Database:
    def __init__(self, data_dir: Path) -> None:
        self.data_dir = Path(data_dir).resolve()
        self.path = self.data_dir / "trip_planner.sqlite3"

    def connect(self) -> sqlite3.Connection:
        self.data_dir.mkdir(parents=True, exist_ok=True)
        connection = sqlite3.connect(self.path, timeout=5, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        connection.execute("PRAGMA journal_mode = WAL")
        return connection

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        connection = self.connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.commit()
        except sqlite3.Error as exc:
            connection.rollback()
            raise DatabaseError("database transaction failed") from exc
        except Exception:
            connection.rollback()
            raise
        finally:
            connection.close()

    def initialize(self) -> None:
        connection = self.connect()
        try:
            connection.execute(
                "CREATE TABLE IF NOT EXISTS schema_migrations ("
                "version INTEGER PRIMARY KEY, applied_at TEXT NOT NULL)"
            )
            applied = {
                row["version"]
                for row in connection.execute("SELECT version FROM schema_migrations")
            }
            pragma_version = int(connection.execute("PRAGMA user_version").fetchone()[0])
            if pragma_version:
                applied.update(range(1, pragma_version + 1))
            unknown = [version for version in applied if version > LATEST_SCHEMA_VERSION]
            if unknown:
                raise UnsupportedSchemaError(
                    f"database schema version {max(unknown)} is newer than supported"
                )
            for version, migration_sql in MIGRATIONS:
                if version > LATEST_SCHEMA_VERSION:
                    continue
                if version in applied:
                    continue
                if version == 27:
                    self._migrate_schema_27(connection)
                    continue
                try:
                    # sqlite3.executescript commits any pending transaction first.
                    # Put BEGIN inside the script so every DDL migration and its
                    # validation remain one rollback unit.
                    connection.executescript("BEGIN IMMEDIATE;\n" + migration_sql)
                    if version == 3:
                        self._copy_legacy_trips(connection)
                    if version == 3:
                        # Keep the historical schema_migrations table compatible with
                        # version-2 tooling; SQLite's user_version records this DDL step.
                        connection.execute("PRAGMA user_version = 3")
                    elif version == 4:
                        self._validate_job_migration(connection)
                        connection.execute("PRAGMA user_version = 4")
                    elif version == 5:
                        connection.execute("PRAGMA user_version = 5")
                    elif version == 6:
                        self._validate_job_extension(connection)
                        connection.execute("PRAGMA user_version = 6")
                    elif version == 7:
                        connection.execute("PRAGMA user_version = 7")
                    elif version == 8:
                        self._validate_hotel_list_job_extension(connection)
                        connection.execute("PRAGMA user_version = 8")
                    elif version == 9:
                        connection.execute("PRAGMA user_version = 9")
                    elif version == 10:
                        self._validate_readiness_job_extension(connection)
                        connection.execute("PRAGMA user_version = 10")
                    elif version == 11:
                        connection.execute("PRAGMA user_version = 11")
                    elif version == 12:
                        self._validate_restaurant_job_extension(connection)
                        connection.execute("PRAGMA user_version = 12")
                    elif version == 13:
                        connection.execute("PRAGMA user_version = 13")
                    elif version == 14:
                        self._validate_ticket_job_extension(connection)
                        connection.execute("PRAGMA user_version = 14")
                    elif version == 15:
                        connection.execute("PRAGMA user_version = 15")
                    elif version == 16:
                        connection.execute("PRAGMA user_version = 16")
                    elif version == 17:
                        connection.execute("PRAGMA user_version = 17")
                    elif version == 18:
                        self._validate_finalization_job_migration(connection)
                        connection.execute("PRAGMA user_version = 18")
                    elif version == 19:
                        connection.execute("PRAGMA user_version = 19")
                    elif version == 20:
                        connection.execute("PRAGMA user_version = 20")
                    elif version == 21:
                        connection.execute("PRAGMA user_version = 21")
                    elif version == 22:
                        connection.execute("PRAGMA user_version = 22")
                    elif version == 23:
                        connection.execute("PRAGMA user_version = 23")
                    elif version == 24:
                        connection.execute("PRAGMA user_version = 24")
                    elif version == 25:
                        connection.execute("PRAGMA user_version = 25")
                    elif version == 26:
                        connection.execute("PRAGMA user_version = 26")
                    else:
                        connection.execute(
                            "INSERT INTO schema_migrations(version, applied_at) "
                            "VALUES (?, strftime('%Y-%m-%dT%H:%M:%fZ', 'now'))",
                            (version,),
                        )
                    connection.commit()
                except Exception:
                    connection.rollback()
                    raise
        except sqlite3.Error as exc:
            connection.rollback()
            raise DatabaseError("database migration failed") from exc
        finally:
            connection.close()

    @staticmethod
    def _quote_identifier(value: str) -> str:
        return '"' + value.replace('"', '""') + '"'

    @staticmethod
    def _schema_27_objects(connection: sqlite3.Connection) -> tuple[sqlite3.Row, ...]:
        """Return explicit schema objects that bind to the shared jobs table."""
        return tuple(
            connection.execute(
                """SELECT type,name,tbl_name,sql FROM sqlite_master
                   WHERE sql IS NOT NULL AND type IN ('index','view','trigger')
                     AND ((type='index' AND tbl_name='jobs')
                       OR (type='view' AND name='knowledge_jobs')
                       OR (type='trigger' AND tbl_name IN ('jobs','knowledge_jobs')))
                   ORDER BY CASE type WHEN 'index' THEN 0 WHEN 'view' THEN 1 ELSE 2 END,name"""
            ).fetchall()
        )

    @staticmethod
    def _schema_27_child_snapshot(connection: sqlite3.Connection) -> tuple[dict, dict]:
        tables = ("trip_versions", "hotel_shortlist_confirmations")
        ddl = {
            table: connection.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()[0]
            for table in tables
        }
        foreign_keys = {
            table: tuple(
                tuple(row)
                for row in connection.execute(f"PRAGMA foreign_key_list({table})")
            )
            for table in tables
        }
        return ddl, foreign_keys

    @staticmethod
    def _validate_schema_27(
        connection: sqlite3.Connection,
        *,
        original_jobs: tuple[tuple, ...],
        original_job_columns: tuple[tuple, ...],
        original_child_ddl: dict,
        original_child_foreign_keys: dict,
        original_schema_objects: dict,
    ) -> None:
        columns = tuple(
            tuple(row)
            for row in connection.execute("PRAGMA table_info(jobs)").fetchall()
        )
        jobs = tuple(
            tuple(row)
            for row in connection.execute(
                "SELECT id,target_kind,target_id,job_type,status,attempt_count,max_attempts,available_at,"
                "lease_owner,lease_expires_at,cancel_requested,error_code,error_message,created_at,updated_at "
                "FROM jobs ORDER BY id"
            ).fetchall()
        )
        if columns != original_job_columns or jobs != original_jobs:
            raise DatabaseError("schema 27 jobs preservation check failed")

        jobs_sql_row = connection.execute(
            "SELECT sql FROM sqlite_master WHERE type='table' AND name='jobs'"
        ).fetchone()
        jobs_sql = jobs_sql_row[0] if jobs_sql_row else ""
        if "planning_request" not in jobs_sql or "trip_plan" not in jobs_sql:
            raise DatabaseError("schema 27 jobs constraints were not extended")
        if connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='jobs_new'"
        ).fetchone():
            raise DatabaseError("schema 27 left an intermediate jobs table")

        current_child_ddl, current_child_foreign_keys = Database._schema_27_child_snapshot(connection)
        if current_child_ddl != original_child_ddl:
            raise DatabaseError("schema 27 changed a jobs child table definition")
        if current_child_foreign_keys != original_child_foreign_keys:
            raise DatabaseError("schema 27 changed a jobs child foreign key")

        current_objects = {
            row["name"]: (row["type"], row["tbl_name"], row["sql"])
            for row in Database._schema_27_objects(connection)
        }
        if current_objects != original_schema_objects:
            raise DatabaseError("schema 27 did not restore shared jobs schema objects")
        if connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='planning_requests'"
        ).fetchone() is None:
            raise DatabaseError("schema 27 planning requests table is missing")
        if connection.execute("PRAGMA foreign_key_check").fetchall():
            raise DatabaseError("schema 27 foreign key check failed")

    def _migrate_schema_27(self, connection: sqlite3.Connection) -> None:
        """Extend shared-job CHECKs without retargeting existing child FKs.

        SQLite rewrites child references when a referenced table is renamed.
        Keep the public ``jobs`` name in place by creating ``jobs_new``, copying
        every column, dropping the old table, and only then renaming the new
        table into its place.  Foreign keys are disabled only on this
        initialization connection and restored even if any migration or
        validation statement fails.
        """
        foreign_keys_were_enabled = bool(
            connection.execute("PRAGMA foreign_keys").fetchone()[0]
        )
        try:
            connection.execute("PRAGMA foreign_keys=OFF")
            if connection.execute("PRAGMA foreign_keys").fetchone()[0] != 0:
                raise DatabaseError("schema 27 could not disable connection foreign keys")

            connection.execute("BEGIN IMMEDIATE")
            original_job_columns = tuple(
                tuple(row)
                for row in connection.execute("PRAGMA table_info(jobs)").fetchall()
            )
            job_column_names = tuple(row[1] for row in original_job_columns)
            expected_job_columns = (
                "id", "target_kind", "target_id", "job_type", "status", "attempt_count",
                "max_attempts", "available_at", "lease_owner", "lease_expires_at",
                "cancel_requested", "error_code", "error_message", "created_at", "updated_at",
            )
            if job_column_names != expected_job_columns:
                raise DatabaseError("schema 27 encountered an unexpected jobs layout")
            original_jobs = tuple(
                tuple(row)
                for row in connection.execute(
                    "SELECT " + ",".join(expected_job_columns) + " FROM jobs ORDER BY id"
                ).fetchall()
            )
            original_child_ddl, original_child_foreign_keys = Database._schema_27_child_snapshot(connection)
            original_schema_objects = {
                row["name"]: (row["type"], row["tbl_name"], row["sql"])
                for row in Database._schema_27_objects(connection)
            }

            # A view that names jobs must not survive while the table is
            # replaced: modern SQLite validates dependent views on rename.
            objects = Database._schema_27_objects(connection)
            for schema_object in objects:
                if schema_object["type"] == "trigger":
                    connection.execute(
                        f"DROP TRIGGER {Database._quote_identifier(schema_object['name'])}"
                    )
            for schema_object in objects:
                if schema_object["type"] == "view":
                    connection.execute(
                        f"DROP VIEW {Database._quote_identifier(schema_object['name'])}"
                    )
            for schema_object in objects:
                if schema_object["type"] == "index":
                    connection.execute(
                        f"DROP INDEX {Database._quote_identifier(schema_object['name'])}"
                    )

            connection.execute(
                """CREATE TABLE jobs_new (
                    id TEXT PRIMARY KEY,
                    target_kind TEXT NOT NULL CHECK(target_kind IN ('knowledge_item','audit_run','hotel_import','hotel_search_session','hotel_property','hotel_decision_run','hotel_list_batch','readiness_run','restaurant_run','ticket_run','planning_request')),
                    target_id TEXT NOT NULL,
                    job_type TEXT NOT NULL CHECK(job_type IN ('knowledge_ocr','knowledge_extract','knowledge_purge','trip_audit','hotel_ocr','hotel_extract','hotel_discover','hotel_evidence','hotel_decide','hotel_list_process','hotel_list_shortlist','hotel_itinerary_finalize','readiness_generate','restaurant_research','ticket_research','trip_plan')),
                    status TEXT NOT NULL CHECK(status IN ('queued','leased','succeeded','retry_wait','failed','cancelled')),
                    attempt_count INTEGER NOT NULL CHECK(attempt_count >= 0),
                    max_attempts INTEGER NOT NULL CHECK(max_attempts > 0),
                    available_at TEXT NOT NULL,
                    lease_owner TEXT,
                    lease_expires_at TEXT,
                    cancel_requested INTEGER NOT NULL DEFAULT 0 CHECK(cancel_requested IN (0,1)),
                    error_code TEXT,
                    error_message TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                )"""
            )
            columns = ",".join(expected_job_columns)
            connection.execute(
                f"INSERT INTO jobs_new({columns}) SELECT {columns} FROM jobs"
            )
            connection.execute("DROP TABLE jobs")
            connection.execute("ALTER TABLE jobs_new RENAME TO jobs")
            connection.execute(MIGRATION_27_SCHEMA)
            connection.execute(
                "CREATE INDEX idx_planning_requests_created ON planning_requests(created_at DESC,id DESC)"
            )

            for schema_object in objects:
                if schema_object["type"] == "index":
                    connection.execute(schema_object["sql"])
            for schema_object in objects:
                if schema_object["type"] == "view":
                    connection.execute(schema_object["sql"])
            for schema_object in objects:
                if schema_object["type"] == "trigger":
                    connection.execute(schema_object["sql"])

            self._validate_schema_27(
                connection,
                original_jobs=original_jobs,
                original_job_columns=original_job_columns,
                original_child_ddl=original_child_ddl,
                original_child_foreign_keys=original_child_foreign_keys,
                original_schema_objects=original_schema_objects,
            )
            connection.execute("PRAGMA user_version=27")
            connection.commit()
        except Exception:
            connection.rollback()
            raise
        finally:
            desired_foreign_keys = 1 if foreign_keys_were_enabled else 0
            connection.execute(f"PRAGMA foreign_keys={desired_foreign_keys}")
            actual_foreign_keys = connection.execute("PRAGMA foreign_keys").fetchone()[0]
            if actual_foreign_keys != desired_foreign_keys:
                raise DatabaseError("schema 27 failed to restore connection foreign keys")

        if connection.execute("PRAGMA foreign_key_check").fetchall():
            raise DatabaseError("schema 27 post-commit foreign key check failed")

    @staticmethod
    def _copy_legacy_trips(connection: sqlite3.Connection) -> None:
        """Copy schema-v2 snapshots into stable trip/version rows atomically."""
        legacy_rows = connection.execute("SELECT * FROM trips_legacy").fetchall()
        for row in legacy_rows:
            trip_id = row["id"]
            version_id = trip_id
            plan_json = row["plan_json"]
            try:
                normalized = json.dumps(
                    json.loads(plan_json), ensure_ascii=False, sort_keys=True, separators=(",", ":")
                )
            except (TypeError, json.JSONDecodeError) as exc:
                raise CorruptDataError("stored trip data is invalid during migration") from exc
            plan_hash = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
            connection.execute(
                "INSERT INTO trips(id,current_version_id,created_at,updated_at,schema_version,city,start_date,end_date,plan_json) "
                "VALUES (?,?,?,?,?,?,?,?,?)",
                (trip_id, version_id, row["created_at"], row["updated_at"], row["schema_version"],
                 row["city"], row["start_date"], row["end_date"], plan_json),
            )
            connection.execute(
                "INSERT INTO trip_versions(id,trip_id,version_no,parent_version_id,plan_schema_version,plan_hash,city,start_date,end_date,plan_json,created_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (version_id, trip_id, 1, None, row["schema_version"], plan_hash, row["city"],
                 row["start_date"], row["end_date"], plan_json, row["created_at"]),
            )
        legacy_count = connection.execute("SELECT COUNT(*) FROM trips_legacy").fetchone()[0]
        new_count = connection.execute("SELECT COUNT(*) FROM trips").fetchone()[0]
        version_count = connection.execute("SELECT COUNT(*) FROM trip_versions").fetchone()[0]
        if legacy_count != new_count or new_count != version_count:
            raise DatabaseError("trip migration consistency check failed")
        connection.execute("DROP TABLE trips_legacy")

    @staticmethod
    def _validate_job_migration(connection: sqlite3.Connection) -> None:
        legacy_count = connection.execute("SELECT COUNT(*) FROM knowledge_jobs_legacy").fetchone()[0]
        new_count = connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        if legacy_count != new_count:
            raise DatabaseError("job migration consistency check failed")
        connection.execute("DROP TABLE knowledge_jobs_legacy")

    @staticmethod
    def _validate_job_extension(connection: sqlite3.Connection) -> None:
        legacy_count = connection.execute("SELECT COUNT(*) FROM jobs_legacy_v4").fetchone()[0]
        new_count = connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        legacy_statuses = dict(
            connection.execute(
                "SELECT status,COUNT(*) FROM jobs_legacy_v4 GROUP BY status"
            ).fetchall()
        )
        new_statuses = dict(
            connection.execute("SELECT status,COUNT(*) FROM jobs GROUP BY status").fetchall()
        )
        invalid = connection.execute(
            "SELECT COUNT(*) FROM jobs WHERE target_kind NOT IN "
            "('knowledge_item','audit_run','hotel_import','hotel_search_session','hotel_property','hotel_decision_run') "
            "OR job_type NOT IN "
            "('knowledge_ocr','knowledge_extract','knowledge_purge','trip_audit','hotel_ocr','hotel_extract','hotel_discover','hotel_evidence','hotel_decide')"
        ).fetchone()[0]
        if legacy_count != new_count or legacy_statuses != new_statuses or invalid:
            raise DatabaseError("job extension migration consistency check failed")
        connection.execute("DROP TABLE jobs_legacy_v4")

    @staticmethod
    def _validate_hotel_list_job_extension(connection: sqlite3.Connection) -> None:
        legacy_count = connection.execute("SELECT COUNT(*) FROM jobs_legacy_v6").fetchone()[0]
        new_count = connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        legacy_statuses = dict(connection.execute("SELECT status,COUNT(*) FROM jobs_legacy_v6 GROUP BY status").fetchall())
        new_statuses = dict(connection.execute("SELECT status,COUNT(*) FROM jobs GROUP BY status").fetchall())
        invalid = connection.execute(
            "SELECT COUNT(*) FROM jobs WHERE target_kind NOT IN "
            "('knowledge_item','audit_run','hotel_import','hotel_search_session','hotel_property','hotel_decision_run','hotel_list_batch') "
            "OR job_type NOT IN "
            "('knowledge_ocr','knowledge_extract','knowledge_purge','trip_audit','hotel_ocr','hotel_extract','hotel_discover','hotel_evidence','hotel_decide','hotel_list_process','hotel_list_shortlist')"
        ).fetchone()[0]
        if legacy_count != new_count or legacy_statuses != new_statuses or invalid:
            raise DatabaseError("hotel list job extension migration consistency check failed")
        connection.execute("DROP TABLE jobs_legacy_v6")

    @staticmethod
    def _validate_readiness_job_extension(connection: sqlite3.Connection) -> None:
        legacy_count = connection.execute("SELECT COUNT(*) FROM jobs_legacy_v9").fetchone()[0]
        new_count = connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        legacy_statuses = dict(connection.execute("SELECT status,COUNT(*) FROM jobs_legacy_v9 GROUP BY status").fetchall())
        new_statuses = dict(connection.execute("SELECT status,COUNT(*) FROM jobs GROUP BY status").fetchall())
        invalid = connection.execute(
            "SELECT COUNT(*) FROM jobs WHERE target_kind NOT IN "
            "('knowledge_item','audit_run','hotel_import','hotel_search_session','hotel_property','hotel_decision_run','hotel_list_batch','readiness_run') "
            "OR job_type NOT IN "
            "('knowledge_ocr','knowledge_extract','knowledge_purge','trip_audit','hotel_ocr','hotel_extract','hotel_discover','hotel_evidence','hotel_decide','hotel_list_process','hotel_list_shortlist','readiness_generate')"
        ).fetchone()[0]
        if legacy_count != new_count or legacy_statuses != new_statuses or invalid:
            raise DatabaseError("readiness job extension migration consistency check failed")
        connection.execute("DROP TABLE jobs_legacy_v9")

    @staticmethod
    def _validate_restaurant_job_extension(connection: sqlite3.Connection) -> None:
        legacy_count = connection.execute("SELECT COUNT(*) FROM jobs_legacy_v11").fetchone()[0]
        new_count = connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        invalid = connection.execute(
            "SELECT COUNT(*) FROM jobs WHERE target_kind NOT IN "
            "('knowledge_item','audit_run','hotel_import','hotel_search_session','hotel_property','hotel_decision_run','hotel_list_batch','readiness_run','restaurant_run') "
            "OR job_type NOT IN "
            "('knowledge_ocr','knowledge_extract','knowledge_purge','trip_audit','hotel_ocr','hotel_extract','hotel_discover','hotel_evidence','hotel_decide','hotel_list_process','hotel_list_shortlist','readiness_generate','restaurant_research')"
        ).fetchone()[0]
        if legacy_count != new_count or invalid:
            raise DatabaseError("restaurant job extension migration consistency check failed")
        connection.execute("DROP TABLE jobs_legacy_v11")

    @staticmethod
    def _validate_ticket_job_extension(connection: sqlite3.Connection) -> None:
        legacy_count = connection.execute("SELECT COUNT(*) FROM jobs_legacy_v13").fetchone()[0]
        new_count = connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        invalid = connection.execute(
            "SELECT COUNT(*) FROM jobs WHERE target_kind NOT IN "
            "('knowledge_item','audit_run','hotel_import','hotel_search_session','hotel_property','hotel_decision_run','hotel_list_batch','readiness_run','restaurant_run','ticket_run') "
            "OR job_type NOT IN "
            "('knowledge_ocr','knowledge_extract','knowledge_purge','trip_audit','hotel_ocr','hotel_extract','hotel_discover','hotel_evidence','hotel_decide','hotel_list_process','hotel_list_shortlist','readiness_generate','restaurant_research','ticket_research')"
        ).fetchone()[0]
        if legacy_count != new_count or invalid:
            raise DatabaseError("ticket job extension migration consistency check failed")
        connection.execute("DROP TABLE jobs_legacy_v13")

    @staticmethod
    def _validate_finalization_job_migration(connection: sqlite3.Connection) -> None:
        legacy_count = connection.execute("SELECT COUNT(*) FROM jobs_legacy_v17").fetchone()[0]
        new_count = connection.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
        if legacy_count != new_count:
            raise DatabaseError("finalization job migration consistency check failed")
        connection.execute("DROP TABLE jobs_legacy_v17")
