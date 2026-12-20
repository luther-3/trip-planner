"""Shared background job domain contracts."""

from enum import StrEnum


class JobTargetKind(StrEnum):
    KNOWLEDGE_ITEM = "knowledge_item"
    AUDIT_RUN = "audit_run"
    HOTEL_IMPORT = "hotel_import"
    HOTEL_SEARCH_SESSION = "hotel_search_session"
    HOTEL_PROPERTY = "hotel_property"
    HOTEL_DECISION_RUN = "hotel_decision_run"
    HOTEL_LIST_BATCH = "hotel_list_batch"
    READINESS_RUN = "readiness_run"
    RESTAURANT_RUN = "restaurant_run"
    TICKET_RUN = "ticket_run"
    PLANNING_REQUEST = "planning_request"


class JobType(StrEnum):
    KNOWLEDGE_OCR = "knowledge_ocr"
    KNOWLEDGE_EXTRACT = "knowledge_extract"
    KNOWLEDGE_PURGE = "knowledge_purge"
    TRIP_AUDIT = "trip_audit"
    HOTEL_OCR = "hotel_ocr"
    HOTEL_EXTRACT = "hotel_extract"
    HOTEL_DISCOVER = "hotel_discover"
    HOTEL_EVIDENCE = "hotel_evidence"
    HOTEL_DECIDE = "hotel_decide"
    HOTEL_LIST_PROCESS = "hotel_list_process"
    HOTEL_LIST_SHORTLIST = "hotel_list_shortlist"
    HOTEL_ITINERARY_FINALIZE = "hotel_itinerary_finalize"
    READINESS_GENERATE = "readiness_generate"
    RESTAURANT_RESEARCH = "restaurant_research"
    TICKET_RESEARCH = "ticket_research"
    TRIP_PLAN = "trip_plan"


class JobStatus(StrEnum):
    QUEUED = "queued"
    LEASED = "leased"
    SUCCEEDED = "succeeded"
    RETRY_WAIT = "retry_wait"
    FAILED = "failed"
    CANCELLED = "cancelled"
