export interface RestaurantEvidence { id: string; predicate: string; value_summary?: unknown; source_kind: string; captured_at?: string; valid_until?: string | null }
export interface RestaurantCandidate { id: string; display_name: string; normalized_name?: string; city?: string; source_kind?: string; resolution_status?: string; dynamic_status?: string; reservation_status?: string; eligibility?: string; reasons?: string[]; evidence?: RestaurantEvidence[] }
export interface RestaurantAnchor { id: string; run_id?: string; candidate_id?: string; display_name?: string; day_pointer: string; meal_segment: string; slot?: string; detour_seconds: number; reason: string; risk?: string[]; dynamic_status?: string; reservation_status?: string; choice?: 'accept'|'dismiss'|'reopen'|null; candidate?: RestaurantCandidate }
export interface DiningArea { id: string; day_pointer: string; kind: string; label: string; radius_meters: number; nearby_poi_count: number; knowledge_match_count: number; applies_to: string; risks?: string[] }
export interface MealOption {
  day_pointer: string
  meal_segment: 'breakfast' | 'lunch' | 'dinner' | string
  display_name: string
  cuisine_type: string
  source_kind: 'local_knowledge' | 'llm' | 'amap' | string
  source_ref?: string
  verification_status?: 'exact_poi' | 'brand_area' | 'unverified' | string
  amap_poi_id?: string | null
  address?: string | null
  area_label?: string
  reason?: string
  risks?: string[]
}
export interface RestaurantRun { id: string; status: string; trip_id?: string; trip_version_id: string; anchors?: RestaurantAnchor[]; areas?: DiningArea[]; meal_options?: MealOption[]; breakfast_options?: MealOption[]; summary?: Record<string, unknown>; preferences?: Record<string, unknown>; config?: Record<string, unknown> }
