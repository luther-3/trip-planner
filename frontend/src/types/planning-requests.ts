export type PlanningRequestStatus =
  | 'queued'
  | 'running'
  | 'succeeded'
  | 'failed'
  | 'interrupted'
  | 'cancelled'

export interface PlanningRequestSummary {
  city: string
  start_date: string
  end_date: string
  travel_days: number
  transportation: string
  accommodation: string
  preferences: string[]
}

/** Public, secret-free projection shared by create, lookup, and status endpoints. */
export interface PlanningRequestDTO {
  schema_version: 1
  request_id: string
  job_id: string
  status: PlanningRequestStatus
  server_id: string
  request_hash: string
  request_summary: PlanningRequestSummary
  planning_run_id: string | null
  trip_id: string | null
  trip_version_id: string | null
  version_no: number | null
  result_available: boolean
  error_code: string | null
  created_at: string
  updated_at: string
  started_at: string | null
  finished_at: string | null
}

export interface PlanningRequestListDTO {
  schema_version: 1
  requests: PlanningRequestDTO[]
  limit: number
}

/** The exact known TripRequest fields accepted by the async planning endpoint. */
export interface PlanningRequestBody {
  city: string
  start_date: string
  end_date: string
  travel_days: number
  transportation: string
  accommodation: string
  preferences: string[]
  free_text_input: string
}

/** Only this non-secret projection is persisted in browser localStorage. */
export interface PlanningRequestPendingRecord {
  schema_version: 1
  key: string
  request_id: string | null
  server_id: string | null
  request_summary: PlanningRequestSummary
  saved_at: string
}
