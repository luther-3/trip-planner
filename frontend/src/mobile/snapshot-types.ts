import type { Attraction, Budget, DayPlan, Hotel, Location, Meal, TripPlan, WeatherInfo } from '@/types'

export type SnapshotAttraction = Omit<Attraction, 'category' | 'rating' | 'image_url' | 'ticket_price'> & {
  category?: string | null
  rating?: number | null
  photos?: string[] | null
  poi_id?: string | null
  image_url?: string | null
  ticket_price?: number | null
}

export type SnapshotMeal = Omit<Meal, 'address' | 'location' | 'description' | 'estimated_cost'> & {
  address?: string | null
  location?: Location | null
  description?: string | null
  estimated_cost?: number | null
}

export type SnapshotHotel = Omit<Hotel, 'location' | 'price_range' | 'rating' | 'distance' | 'type' | 'estimated_cost'> & {
  location?: Location | null
  price_range: string | null
  rating: string | number | null
  distance: string | null
  type: string | null
  estimated_cost?: number | null
}

export type SnapshotDay = Omit<DayPlan, 'hotel' | 'attractions' | 'meals'> & {
  hotel?: SnapshotHotel | null
  attractions: SnapshotAttraction[]
  meals: SnapshotMeal[]
}

export type SnapshotTripPlan = Omit<TripPlan, 'days' | 'budget'> & {
  days: SnapshotDay[]
  budget?: Budget | null
  weather_info: WeatherInfo[]
}

export interface SnapshotWire {
  schema_version: 1
  payload_json: string
  payload_sha256: string
}

export type ChecklistState = 'disabled' | 'absent' | 'pending' | 'ready' | 'partial' | 'stale' | 'failed'

export interface SnapshotReadinessEvidence {
  title: string | null
  excerpt: string | null
  authority: string
  captured_at: string
  valid_until: string | null
}

export interface SnapshotReadinessItem {
  id: string
  title: string
  description: string
  target_label: string
  domain: 'audit' | 'restaurant' | 'ticket' | 'manual'
  action_type: 'reservation' | 'ticket_purchase' | 'identity_prepare' | 'requirement_check' | 'document_prepare' | 'other'
  severity: 'blocking' | 'important' | 'info'
  progress: 'pending' | 'completed' | 'dismissed' | 'stale'
  official_open_at: string | null
  official_deadline: string | null
  suggested_check_at: string | null
  deadline_kind: 'none' | 'official' | 'suggested'
  trusted_url: string | null
  materials: string[]
  user_note: string | null
  user_due_at: string | null
  evidence: SnapshotReadinessEvidence[]
}

export interface SnapshotTicketEvidence {
  title: string | null
  excerpt: string | null
  authority: string
  source_url: string | null
  captured_at: string
  valid_until: string | null
  is_stale: boolean
}

export interface SnapshotReleaseRule {
  kind: 'none' | 'fixed_datetime' | 'rolling_advance_days' | 'daily_time_unknown_date' | 'unknown'
  fixed_datetime: string | null
  advance_days: number | null
  daily_time: string | null
  timezone: 'Asia/Shanghai'
}

export interface SnapshotTicketItem {
  id: string
  target_label: string
  visit_date: string
  requirement: 'not_required' | 'free_reservation' | 'timed_reservation' | 'paid_ticket' | 'on_site' | 'unknown' | 'conflict'
  real_name_status: 'required' | 'not_required' | 'unknown' | 'conflict'
  release_rule: SnapshotReleaseRule
  official_open_at: string | null
  official_deadline: string | null
  suggested_check_at: string | null
  official_url: string | null
  materials: string[]
  ticket_price_text: string | null
  rule_text: string | null
  status: 'confirmed' | 'unknown' | 'conflict' | 'unavailable'
  checked_at: string
  valid_until: string | null
  evidence: SnapshotTicketEvidence[]
}

export interface SnapshotChecklistSection<TItem> {
  state: ChecklistState
  run_id: string | null
  trip_version_id: string | null
  plan_hash: string | null
  captured_at: string | null
  items: TItem[]
}

export interface SnapshotHotelSelection {
  status: 'user_selected'
  name: string
  property_id: string
  source_version_id: string
}

export interface SnapshotPayload {
  schema_version: 1
  server_id: string
  trip_id: string
  trip_version_id: string
  version_no: number
  plan_hash: string
  trip_created_at: string
  exported_at: string
  plan: SnapshotTripPlan
  hotel_selection: SnapshotHotelSelection | null
  readiness: SnapshotChecklistSection<SnapshotReadinessItem>
  tickets: SnapshotChecklistSection<SnapshotTicketItem>
}

export interface StoredSnapshotRecord {
  storage_schema_version: 1
  saved_at: string
  wire: SnapshotWire
}

export interface SavedTripSummary {
  server_id: string
  trip_id: string
  trip_version_id: string
  version_no: number
  plan_hash: string
  payload_sha256: string
  city: string
  start_date: string
  end_date: string
  saved_at: string
}

export interface SnapshotScanResult {
  trips: SavedTripSummary[]
  invalid_count: number
  file_count: number
}

export interface SnapshotTripReadResult {
  record: StoredSnapshotRecord | null
  payload: SnapshotPayload | null
  invalid_count: number
  file_count: number
}

export interface RemoteTripItem {
  trip_id: string
  trip_version_id: string
  version_no: number
  plan_hash: string
  city: string
  start_date: string
  end_date: string
  updated_at: string
}

export interface RemoteTripList {
  server_id: string
  items: RemoteTripItem[]
  total: number
  offset: number
  limit: number
}

export interface SnapshotCommitContext {
  server_id: string
  expected: RemoteTripItem
  isSessionCurrent: () => boolean
}
