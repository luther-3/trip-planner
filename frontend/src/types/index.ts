// 类型定义

export interface Location {
  longitude: number
  latitude: number
}

export interface Attraction {
  name: string
  address: string
  location: Location
  visit_duration: number
  description: string
  category?: string
  rating?: number
  image_url?: string
  ticket_price?: number
}

export interface Meal {
  type: 'breakfast' | 'lunch' | 'dinner' | 'snack'
  name: string
  address?: string
  location?: Location
  description?: string
  estimated_cost?: number
}

export interface Hotel {
  name: string
  address: string
  location?: Location
  price_range: string | null
  rating: string | number | null
  distance: string | null
  type: string | null
  estimated_cost?: number
}

export interface Budget {
  total_attractions: number
  total_hotels: number
  total_meals: number
  total_transportation: number
  total: number
}

export interface DayPlan {
  date: string
  day_index: number
  description: string
  transportation: string
  accommodation: string
  hotel?: Hotel
  attractions: Attraction[]
  meals: Meal[]
}

export interface WeatherInfo {
  date: string
  day_weather: string
  night_weather: string
  day_temp: number | string
  night_temp: number | string
  wind_direction: string
  wind_power: string
}

export interface TripPlan {
  city: string
  start_date: string
  end_date: string
  days: DayPlan[]
  weather_info: WeatherInfo[]
  overall_suggestions: string
  budget?: Budget
}

export interface TripFormData {
  city: string
  start_date: string
  end_date: string
  travel_days: number
  transportation: string
  accommodation: string
  preferences: string[]
  free_text_input: string
}

export interface TripPlanResponse {
  success: boolean
  message: string
  trip_id?: string
  data?: TripPlan
  planning?: PlanningMetadata
  hotel_selection?: HotelSelectionMetadata | null
}

export interface HotelSelectionMetadata {
  status: string
  name?: string
  property_id?: string
  source_version_id?: string
}

export interface PlanningCallBudget {
  limit: number
  used: number
  remaining: number
}

export interface PlanningSource {
  provider: string
  purpose: string
  status: 'success' | 'partial' | 'unavailable' | 'failed' | string
  source_ref?: string | null
  captured_at?: string | null
  call_budget: PlanningCallBudget
  error_code?: string | null
  missing?: string[]
  data?: unknown
}

export interface PlanningKnowledgeRef {
  claim_id: string
  entity_type: string
  entity_id: string
  entity_name: string
  predicate: string
  evidence_text: string
  source_url?: string | null
  target_pointer: string
  usage: 'used' | string
  usage_basis: 'used_fact' | 'entity_recall' | string
}

export interface PlanningKnowledgeMetadata {
  city: string
  considered_claim_ids: string[]
  considered_count: number
  used_claim_refs: PlanningKnowledgeRef[]
  used_count: number
}

export interface PlanningMetadata {
  run_id?: string | null
  status: 'success' | 'partial' | 'failed' | 'legacy' | string
  legacy: boolean
  call_budget: number
  calls_used: number
  error_code?: string | null
  sources: PlanningSource[]
  summary?: Record<string, unknown> | null
  trip_version_id?: string | null
  knowledge?: PlanningKnowledgeMetadata | null
  considered_claim_ids?: string[]
  used_claim_refs?: PlanningKnowledgeRef[]
}

