export type HotelTransport = 'public_transit' | 'taxi'
export type HotelWorkflowStatus = 'queued' | 'discovering' | 'ready' | 'running' | 'completed' | 'partial' | 'failed' | 'cancelled'

export interface HotelSearchContext {
  check_in_date: string
  check_out_date: string
  adults: number
  children: number
  rooms: number
  currency: 'CNY'
  max_total_price_minor: number
  transportation: HotelTransport
  center_preference: boolean
  departure?: {
    kind: 'domestic_flight' | 'international_flight' | 'train'
    terminal_name: string
    terminal_poi_id?: string
    departure_at: string
    arrival_buffer_minutes?: number
  }
}

export interface HotelArea {
  id: string
  name: string
  center_longitude: number
  center_latitude: number
  radius_meters: number
  selection_status: string
  metrics?: Record<string, unknown>
}

export interface HotelSession {
  id: string
  session_id?: string
  trip_id: string
  trip_version_id: string
  status: HotelWorkflowStatus
  context: HotelSearchContext
  recommended_areas: HotelArea[]
  discovered_hotels: Array<Record<string, unknown>>
  failure_code?: string
  failure_message?: string
  capabilities?: { text_import: boolean; image_import: boolean }
}

export interface HotelDraftOffer {
  hotel_name: string
  address?: string
  displayed_price_minor: number
  price_scope: 'per_room_per_night' | 'all_rooms_per_night' | 'stay_total_all_rooms'
  tax_status: 'included' | 'excluded' | 'unknown'
  availability: 'available' | 'unavailable' | 'unknown'
  source_offer_ref?: string
  room_name?: string
  [key: string]: unknown
}

export interface HotelImportDetail {
  id: string
  session_id: string
  status: string
  source_platform: string
  source_url?: string
  context: HotelSearchContext
  extraction_artifact_id?: string
  draft_rows: HotelDraftOffer[]
  assets: Array<Record<string, unknown>>
  failure_code?: string
  failure_message?: string
}

export interface HotelDecisionCandidate {
  id: string
  property_id: string
  hotel_name?: string
  candidate_slot: 'strict_1' | 'strict_2' | 'alternative' | 'unselected'
  eligibility: string
  eligibility_reasons: string[]
  newness_tier: number
  opening_status: string
  maturity_risk: number
  total_commute_seconds?: number
  worst_day_commute_seconds?: number
  total_transfer_count?: number
  metro_entrance_walk_meters?: number
  normalized_total_price_minor?: number
  comparable_group?: string
  explanation: string
  alternative_dimensions: string[]
  evidence_ids?: string[]
  fixed_facts: { property_id: string; area_id?: string; opening_date_conservative?: string }
}

export interface HotelDecisionDetail {
  id: string
  trip_id: string
  trip_version_id: string
  session_id: string
  status: HotelWorkflowStatus
  created_at: string
  summary?: {
    eligible_count?: number
    selected_count?: number
    route_unknown_count?: number
    no_solution_reason?: string
    departure_calculation?: Record<string, unknown>
  }
  error_code?: string
  error_message?: string
  inputs: Array<Record<string, unknown>>
  candidates: HotelDecisionCandidate[]
  routes: Array<Record<string, unknown>>
  pending_price_hotels: Array<Record<string, unknown>>
}

export interface HotelReviewIssue {
  id: string
  issue_kind: string
  target_kind: string
  target_id: string
  details_json: string
  status: string
  updated_at: string
}

export type HotelListStatus = 'received'|'processing'|'partial'|'review_required'|'shortlist_ready'|'confirmed'|'archived'|'failed'|'recycled'
export interface HotelListQueryContext {check_in_date:string;check_out_date:string;adults:number;children:number;rooms:number;currency:'CNY';max_total_price_minor:number;transportation:HotelTransport;accepted_area_ids:string[];strategy_kind?:HotelThinFlowStrategyKind|null;strategy_area_id?:string|null;ranking_preference?:HotelThinFlowRankingPreference|null;sort_label:string;filter_claims:Record<string,unknown>}
export interface HotelListIssueSourceSlice { slice_id:string; asset_sequence:number; slice_sequence:number; y_start:number; y_end:number; pixel_width:number; pixel_height:number; candidate_names:string[] }
export interface HotelListIssue { id:string; issue_kind:string; target_kind:string; target_id:string; status:string; details_json:string; updated_at?:string; source_slice?:HotelListIssueSourceSlice }
export interface HotelListBatch { id:string; session_id:string; status:HotelListStatus; source_platform:string; coverage_digest:string; asset_count:number; slice_count:number; failed_slice_count:number; observation_count:number; strategy_kind?:HotelThinFlowStrategyKind|null; strategy_area_id?:string|null; ranking_preference?:HotelThinFlowRankingPreference|null; issues:HotelListIssue[] }
export interface HotelListCandidate { id:string; logical_key:string; property_id?:string; resolution_status:string; status:string; data:Record<string,unknown> }
export interface HotelShortlistEntry { id:string;candidate_id:string;property_id:string;candidate_summary:{hotel_name:string;visible_start_price_minor?:number;rating_text?:string};slot:'core_1'|'core_2'|'core_3'|'diversity_price'|'diversity_area_or_newness';position:number;reason_codes_json:string;metrics_json:string }
export interface HotelShortlist { id:string;batch_id:string;candidate_digest:string;kind:'auto_draft'|'proposal'|'user_override';confirmed:boolean;strategy_kind?:HotelThinFlowStrategyKind|null;strategy_area_id?:string|null;ranking_preference?:HotelThinFlowRankingPreference|null;entries:HotelShortlistEntry[] }

/** User-facing aggregate returned by the thin hotel workflow facade. */
export type HotelThinFlowStage =
  | HotelWorkflowStatus
  | 'names_confirmed_waiting_enrichment'
  | 'name_review'
  | 'enrichment_processing'
  | 'enrichment_failed'
  | 'shortlist_ready'
  | 'finalization_waiting'
  | 'finalization_processing'
  | 'finalization_failed'

export type HotelThinSourcePlatform = 'ctrip' | 'meituan' | 'fliggy'

export interface HotelThinFlowLocation {
  longitude: number
  latitude: number
}

export interface HotelThinFlowAttraction {
  name: string
  address: string
  poi_id: string | null
  location: HotelThinFlowLocation
  day_index: number
}

export interface HotelThinFlowSkeleton {
  city: string
  start_date: string
  end_date: string
  day_count: number
  attraction_count: number
  must_attractions: HotelThinFlowAttraction[]
  optional_attractions: HotelThinFlowAttraction[]
  compatibility_mode: boolean
}

export interface HotelThinFlowAreaMetrics extends Record<string, unknown> {
  total_transit_seconds?: number | null
  worst_leg_seconds?: number | null
  transfer_count?: number | null
  station_poi_id?: string | null
  city_core_transit_seconds?: number | null
  city_core_name?: string | null
  metro_walk_meters?: number | null
  distance_to_city_core_meters?: number | null
  distance_to_attraction_centroid_meters?: number | null
  anchor_coverage?: {
    covered: number
    total: number
    ratio: number
    must_covered: number
    must_total: number
    must_ratio: number
    covered_names?: string[]
    unknown_names?: string[]
  }
  commercial_evidence?: {
    commercial_count: number
    dining_count: number
    hotel_count: number
    poi_names?: string[]
    hotel_fallback_used?: boolean
    hotel_fallback_poi_names?: string[]
    source_ref?: string
  }
  relative_to_central?: {
    reference_area_id?: string | null
    extra_total_transit_seconds?: number | null
    extra_city_core_transit_seconds?: number | null
    extra_distance_to_city_core_meters?: number | null
  }
  strategy_kind?: HotelThinFlowStrategyKind
  strategy_label?: string
  benefit_attractions?: string[]
  commute_facts?: Record<string, unknown>
  price_tendency_hypothesis?: {
    kind: string
    is_fact: false
  }
  llm_explanation?: string
  provenance?: string
}

export type HotelThinFlowStrategyKind = 'central_convenience' | 'balanced' | 'value_potential'
export type HotelThinFlowRankingPreference = HotelThinFlowStrategyKind

export interface HotelThinFlowArea {
  id: string
  strategy_kind: HotelThinFlowStrategyKind
  title: string
  name: string
  search_text: string
  selection_status: string
  center: HotelThinFlowLocation
  radius_meters: number
  metrics: HotelThinFlowAreaMetrics
  explanation: string
}

export interface HotelThinFlowBatch {
  id: string
  status: HotelListStatus
  source_platform: HotelThinSourcePlatform | string
  captured_at: string
  failure_code: string | null
  name_confirmation_hash: string | null
  enrichment_digest: string | null
  processing_progress?: HotelThinFlowProcessingProgress | null
  strategy_kind?: HotelThinFlowStrategyKind | null
  strategy_area_id?: string | null
  ranking_preference?: HotelThinFlowRankingPreference | null
}

export interface HotelThinFlowProcessingProgress {
  total: number
  completed: number
  failed: number
  pending: number
  active: number
  status: 'pending' | 'started' | 'completed' | 'partial' | 'incomplete' | 'error' | 'cancelled' | 'unknown' | string
  job_id: string | null
  job_status: string | null
  error_code: string | null
}

export interface HotelThinFlowJob {
  id?: string
  status: string
  error_code: string | null
}

export interface HotelThinFlowName {
  id: string
  logical_key: string
  name: string
  position: number
  card_order: number | null
  visible_start_price_minor: number | null
  distance_text: string | null
  opening_signal_text: string | null
  status: string
}

export interface HotelThinFlowNameConfirmation {
  confirmed: boolean
  digest: string | null
}

export interface HotelThinFlowShortlistCandidateMetrics extends Record<string, unknown> {
  total_commute_seconds?: number | null
  worst_day_seconds?: number | null
  transfer_count?: number | null
  metro_walk_meters?: number | null
  opening_verified_new?: boolean | null
  list_starting_price_minor?: number | null
  opening_year?: number | null
  opening_status?: string
  maturity_risk?: boolean | null
}

export interface HotelThinFlowShortlistCandidate {
  selection_token: string
  position: number
  name: string
  metrics: HotelThinFlowShortlistCandidateMetrics
  reasons: string[]
}

export interface HotelThinFlowFunnel {
  confirmed_names: number
  resolve_input: number
  resolve_attempted: number
  resolve_succeeded: number
  resolve_failed: number
  resolve_ambiguous: number
  unique_properties: number
  prescreen_input: number
  prescreen_attempted: number
  prescreen_succeeded: number
  route_rejected: number
  metro_gate_rejected: number
  eligible: number
  selected: number
  budget_limited: boolean
  reason_counts: Record<string, number>
  reasons: Array<{ code: string; count: number }>
}

export interface HotelThinFlowShortlist {
  id: string
  supersedes_id?: string | null
  strategy_kind?: HotelThinFlowStrategyKind | null
  strategy_area_id?: string | null
  ranking_preference?: HotelThinFlowRankingPreference | null
  digest: string
  status: 'ready' | string
  candidates: HotelThinFlowShortlistCandidate[]
  funnel?: HotelThinFlowFunnel | null
}

export interface HotelThinFlowFinalSelection {
  status: string
  selection_token: string
  result_trip_version_id: string | null
  change_summary: string | null
  hotel_return_explanation: string | null
  meal_followup?: HotelThinFlowMealFollowup | null
}

export interface HotelThinFlowMealFollowup {
  status: 'pending' | 'failed' | 'disabled' | 'stale' | 'unavailable' | string
  run_id: string | null
  job_id?: string | null
  reused?: boolean
  error_code?: string | null
}

export interface HotelThinFlowPending {
  enrichment: boolean
  final_hotel: boolean
  final_trip_version: boolean
}

export interface HotelThinFlowMealCompletion {
  status: 'not_applicable' | 'absent' | 'pending' | 'partial' | 'ready' | 'failed' | 'stale' | 'disabled' | 'unavailable' | string
  run_id: string | null
  result_trip_version_id: string | null
  error_code?: string | null
}

export interface HotelThinFlow {
  session_id: string
  trip_id: string
  trip_version_id: string
  is_current: boolean
  stale: boolean
  stage: HotelThinFlowStage
  status: HotelWorkflowStatus
  skeleton: HotelThinFlowSkeleton
  transportation: HotelTransport
  area_discovery_summary?: Record<string, unknown> | null
  area_discovery_error?: { code?: string | null; message?: string | null } | null
  recommended_areas: HotelThinFlowArea[]
  selected_area: HotelThinFlowArea | null
  batch: HotelThinFlowBatch | null
  enrichment_job: HotelThinFlowJob | null
  shortlist: HotelThinFlowShortlist | null
  enrichment_funnel?: HotelThinFlowFunnel | null
  names: HotelThinFlowName[]
  name_confirmation: HotelThinFlowNameConfirmation
  current_names_digest: string
  confirmed_digest: string | null
  final_selection: HotelThinFlowFinalSelection | null
  finalization_job: HotelThinFlowJob | null
  meal_completion?: HotelThinFlowMealCompletion
  pending: HotelThinFlowPending
}

export interface HotelThinFlowCreateResponse {
  session_id: string
  trip_id: string
  trip_version_id: string
  status: string
  reused: boolean
}

export interface HotelThinFlowAreaSelectionRequest {
  area_id: string
  expected_area_id: string | null
}

export interface HotelThinFlowAreaSelectionResponse {
  session_id: string
  area_id: string
  status: 'accepted' | string
  reused: boolean
}

export interface HotelThinFlowListImagesInput {
  files: File[]
  source_platform: HotelThinSourcePlatform
  captured_at: string
}

export interface HotelThinFlowListImagesResponse {
  batch_id: string
  status: 'received' | string
  reused: boolean
}

export interface HotelThinFlowNamesEditRequest {
  names: string[]
  expected_digest: string
}

export interface HotelThinFlowNamesEditResponse {
  session_id: string
  names: HotelThinFlowName[]
  digest: string
}

export interface HotelThinFlowConfirmNamesRequest {
  expected_digest: string
}

export interface HotelThinFlowConfirmNamesResponse {
  session_id: string
  batch_id: string
  digest: string
  reused: boolean
  stage: 'names_confirmed_waiting_enrichment' | string
}

export interface HotelThinFlowRetryEnrichmentResponse {
  session_id: string
  batch_id: string
  digest: string
  job_id: string
  reused: boolean
  stage: string
}

export interface HotelThinFlowFinalHotelRequest {
  selection_token: string
  expected_shortlist_id: string
  expected_digest: string
}

export interface HotelThinFlowFinalHotelResponse {
  confirmation_id: string
  job_id: string
  result_trip_version_id?: string
  stage: 'finalization_waiting' | 'finalization_processing' | 'completed' | string
  reused: boolean
  requeued?: boolean
}
