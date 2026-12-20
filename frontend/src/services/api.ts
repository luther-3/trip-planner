import axios, { AxiosError } from 'axios'
import type { TripFormData, TripPlan, TripPlanResponse } from '@/types'
import type { AuditDetail, AuditRun } from '@/types/audit'
import type { HotelDecisionDetail, HotelImportDetail, HotelListBatch, HotelListCandidate, HotelReviewIssue, HotelSearchContext, HotelSession, HotelShortlist, HotelThinFlow, HotelThinFlowAreaSelectionRequest, HotelThinFlowAreaSelectionResponse, HotelThinFlowConfirmNamesRequest, HotelThinFlowConfirmNamesResponse, HotelThinFlowCreateResponse, HotelThinFlowFinalHotelRequest, HotelThinFlowFinalHotelResponse, HotelThinFlowListImagesResponse, HotelThinFlowNamesEditRequest, HotelThinFlowNamesEditResponse, HotelThinFlowRankingPreference, HotelThinFlowRetryEnrichmentResponse, HotelThinSourcePlatform } from '@/types/hotels'
import type { RestaurantRun } from '@/types/restaurants'
import type { TicketRun } from '@/types/tickets'
import type { PlanningRequestBody, PlanningRequestDTO, PlanningRequestListDTO } from '@/types/planning-requests'
import { createIdempotencyKey } from '@/utils/idempotency'

const PLANNING_REQUEST_TIMEOUT_MS = 10_000

const apiClient = axios.create({
  baseURL: '',
  timeout: 120000,
  withCredentials: true,
  headers: { 'Content-Type': 'application/json' }
})

apiClient.interceptors.response.use(
  response => response,
  (error: AxiosError) => {
    const requestPath = error.config?.url?.split('?', 1)[0]
    if (error.response?.status === 401 && requestPath !== '/api/auth/session') {
      window.dispatchEvent(new Event('auth-required'))
    }
    return Promise.reject(error)
  }
)

function detail(error: unknown, fallback: string): string {
  if (axios.isAxiosError(error)) {
    const data = error.response?.data as { detail?: string | { error_code?: string; message?: string } } | undefined
    if (typeof data?.detail === 'string') return data.detail
    if (data?.detail && typeof data.detail === 'object') {
      return data.detail.message || data.detail.error_code || fallback
    }
    return error.message || fallback
  }
  return error instanceof Error ? error.message : fallback
}

export async function login(password: string): Promise<void> {
  try { await apiClient.post('/api/auth/login', { password }) }
  catch (error) { throw new Error(detail(error, '登录失败')) }
}

export async function logout(): Promise<void> {
  await apiClient.post('/api/auth/logout')
}

export async function hasSession(): Promise<boolean> {
  try { await apiClient.get('/api/auth/session'); return true }
  catch (error) {
    if (axios.isAxiosError(error) && error.response?.status === 401) return false
    throw error
  }
}

export async function generateTripPlan(formData: TripFormData): Promise<TripPlanResponse> {
  try {
    return (await apiClient.post<TripPlanResponse>('/api/trip/plan', formData, { timeout: 600000 })).data
  } catch (error) { throw new Error(detail(error, '生成旅行计划失败')) }
}

/** M6 explicit async endpoint; the legacy /api/trip/plan contract above stays unchanged. */
export async function createPlanningRequest(body: PlanningRequestBody, key: string): Promise<PlanningRequestDTO> {
  return (await apiClient.post<PlanningRequestDTO>(
    '/api/trip/plan-requests',
    body,
    { timeout: PLANNING_REQUEST_TIMEOUT_MS, headers: { 'Idempotency-Key': key, 'Cache-Control': 'no-store' } },
  )).data
}

export async function getPlanningRequestByKey(key: string): Promise<PlanningRequestDTO> {
  return (await apiClient.get<PlanningRequestDTO>('/api/trip/plan-requests/by-key', {
    timeout: PLANNING_REQUEST_TIMEOUT_MS,
    headers: { 'Idempotency-Key': key, 'Cache-Control': 'no-store' },
  })).data
}

export async function getPlanningRequest(requestId: string): Promise<PlanningRequestDTO> {
  return (await apiClient.get<PlanningRequestDTO>(`/api/trip/plan-requests/${encodeURIComponent(requestId)}`, {
    timeout: PLANNING_REQUEST_TIMEOUT_MS,
    headers: { 'Cache-Control': 'no-store' },
  })).data
}

export async function listRecentPlanningRequests(limit = 10): Promise<PlanningRequestListDTO> {
  return (await apiClient.get<PlanningRequestListDTO>('/api/trip/plan-requests', {
    params: { limit },
    timeout: PLANNING_REQUEST_TIMEOUT_MS,
    headers: { 'Cache-Control': 'no-store' },
  })).data
}

export async function getPlanningRequestResult(requestId: string): Promise<TripPlanResponse> {
  return (await apiClient.get<TripPlanResponse>(
    `/api/trip/plan-requests/${encodeURIComponent(requestId)}/result`,
    { timeout: PLANNING_REQUEST_TIMEOUT_MS, headers: { 'Cache-Control': 'no-store' } },
  )).data
}

export async function getSavedTripResponse(id: string): Promise<TripPlanResponse> {
  try {
    const response = await apiClient.get<TripPlanResponse>(`/api/trips/${encodeURIComponent(id)}`)
    if (!response.data.data) throw new Error('行程数据为空')
    return response.data
  } catch (error) { throw new Error(detail(error, '读取行程失败')) }
}

export async function getSavedTrip(id: string): Promise<TripPlan> {
  const response = await getSavedTripResponse(id)
  return response.data as TripPlan
}

export async function createAudit(tripId: string, idempotencyKey: string): Promise<AuditRun> {
  return (await apiClient.post(`/api/trips/${encodeURIComponent(tripId)}/audits`, {}, { headers: { 'Idempotency-Key': idempotencyKey } })).data
}

export async function getAudit(auditId: string): Promise<AuditDetail> {
  return (await apiClient.get(`/api/audits/${encodeURIComponent(auditId)}`)).data
}

export async function cancelAudit(auditId: string): Promise<AuditRun> {
  return (await apiClient.post(`/api/audits/${encodeURIComponent(auditId)}/cancel`)).data
}

export interface ReadinessAction {
  id: string; title: string; description: string; severity: 'blocking' | 'important' | 'info'
  progress: 'pending' | 'completed' | 'dismissed' | 'stale'; action_type: string
  official_open_at?: string; official_deadline?: string; suggested_check_at?: string
  is_expired?: boolean; requires_recheck?: boolean; history?: Record<string, unknown>
  trusted_domain?: string; materials: string[]; evidence: Array<{ source_ref: string; source_kind: string; title?: string; excerpt?: string; captured_at: string; is_expired?: boolean }>
  user_note?: string; user_due_at?: string; is_overdue?: boolean
}
export interface ReadinessRun { id: string; status: string; trip_id?: string; trip_version_id: string; is_current_trip_version: boolean; actions: ReadinessAction[]; summary?: Record<string, unknown>; producer_issues?: unknown[] }
export async function listTripVersions(tripId: string) { return (await apiClient.get(`/api/trips/${encodeURIComponent(tripId)}/versions`)).data as Array<{ trip_version_id: string; version_no: number; is_current: boolean }> }
export async function createReadinessRun(tripId: string, versionId: string, key: string, auditRunId?: string) { return (await apiClient.post(`/api/trips/${encodeURIComponent(tripId)}/readiness-runs`, { expected_trip_version_id: versionId, audit_run_id: auditRunId }, { headers: { 'Idempotency-Key': key } })).data as { run_id: string; status: string } }
export async function getCurrentReadiness(tripId: string) { return (await apiClient.get(`/api/trips/${encodeURIComponent(tripId)}/readiness/current`)).data as ReadinessRun }
export async function getReadinessRun(runId: string) { return (await apiClient.get(`/api/readiness-runs/${encodeURIComponent(runId)}`)).data as ReadinessRun }
export async function cancelReadinessRun(runId: string) { return (await apiClient.post(`/api/readiness-runs/${encodeURIComponent(runId)}/cancel`)).data as { run_id: string; status: string } }
export async function readinessEvent(actionId: string, eventType: 'complete' | 'dismiss' | 'reopen', key: string) { return (await apiClient.post(`/api/readiness-actions/${encodeURIComponent(actionId)}/events`, { event_type: eventType }, { headers: { 'Idempotency-Key': key } })).data }
export async function readinessOverride(actionId: string, patch: { display_title?: string; user_note?: string; user_due_at?: string; extra_materials?: string[] }, key: string) { return (await apiClient.post(`/api/readiness-actions/${encodeURIComponent(actionId)}/override`, patch, { headers: { 'Idempotency-Key': key } })).data }
export async function createManualReadiness(runId: string, payload: { title: string; description?: string; materials?: string[] }, key: string) { return (await apiClient.post(`/api/readiness-runs/${encodeURIComponent(runId)}/actions/manual`, payload, { headers: { 'Idempotency-Key': key } })).data }
export async function createRestaurantRun(tripId: string, versionId: string, payload: Record<string, unknown>, key: string) { return (await apiClient.post(`/api/trips/${encodeURIComponent(tripId)}/restaurant-runs`, { expected_trip_version_id: versionId, ...payload }, { headers: { 'Idempotency-Key': key } })).data as { run_id: string; status: string } }
export async function getCurrentRestaurants(tripId: string) { return (await apiClient.get(`/api/trips/${encodeURIComponent(tripId)}/restaurants/current`)).data as RestaurantRun }
export async function getRestaurantRun(runId: string) { return (await apiClient.get(`/api/restaurant-runs/${encodeURIComponent(runId)}`)).data as RestaurantRun }
export async function refreshTripMeals(tripId: string, versionId: string, key: string) { return (await apiClient.post(`/api/trips/${encodeURIComponent(tripId)}/meal-refresh`, { expected_trip_version_id: versionId }, { headers: { 'Idempotency-Key': key } })).data as { run_id: string; status: string } }
export async function cancelRestaurantRun(runId: string) { return (await apiClient.post(`/api/restaurant-runs/${encodeURIComponent(runId)}/cancel`)).data }
export async function restaurantChoice(anchorId: string, eventType: 'accept'|'dismiss'|'reopen', key: string) { return (await apiClient.post(`/api/restaurant-anchors/${encodeURIComponent(anchorId)}/events`, { event_type: eventType }, { headers: { 'Idempotency-Key': key } })).data }
export async function createTicketRun(tripId: string, versionId: string, key: string, auditRunId?: string) { return (await apiClient.post(`/api/trips/${encodeURIComponent(tripId)}/ticket-runs`, { expected_trip_version_id: versionId, audit_run_id: auditRunId }, { headers: { 'Idempotency-Key': key } })).data as { run_id: string; status: string } }
export async function getCurrentTickets(tripId: string) { return (await apiClient.get(`/api/trips/${encodeURIComponent(tripId)}/tickets/current`)).data as TicketRun }
export async function getTicketRun(runId: string) { return (await apiClient.get(`/api/ticket-runs/${encodeURIComponent(runId)}`)).data as TicketRun }
export async function cancelTicketRun(runId: string) { return (await apiClient.post(`/api/ticket-runs/${encodeURIComponent(runId)}/cancel`)).data }
export async function addTicketEvidence(itemId: string, payload: { text: string; source_url?: string; selected_target: string }, key: string) { return (await apiClient.post(`/api/ticket-items/${encodeURIComponent(itemId)}/evidence`, payload, { headers: { 'Idempotency-Key': key } })).data as { evidence_id: string; rerun_id?: string } }
export async function listTicketIssues(status: 'open'|'resolved'|'rejected' = 'open', runId?: string) { return (await apiClient.get('/api/ticket-review-issues', { params: { status, run_id: runId } })).data as { issues: TicketRun['issues'] } }
export async function resolveTicketIssue(issueId: string, status: 'resolved'|'rejected', note: string | undefined, key: string) { return (await apiClient.post(`/api/ticket-review-issues/${encodeURIComponent(issueId)}/resolve`, { status, note }, { headers: { 'Idempotency-Key': key } })).data }

export interface AppCapabilities {
  audit_enabled: boolean
  restaurant_enabled: boolean
  ticket_enabled: boolean
  readiness_enabled: boolean
  hotel_thin_flow_enabled: boolean
}

export interface HealthResponse {
  status: string
  service: string
  version: string
  capabilities?: Partial<AppCapabilities> & { trip_plan_async?: unknown }
}

export interface RuntimeMapConfig {
  configured: boolean
  key: string | null
  service_path: '/_AMapService'
}

export async function getRuntimeMapConfig(): Promise<RuntimeMapConfig> {
  try {
    return (await apiClient.get<RuntimeMapConfig>('/api/map/runtime-config', {
      headers: { 'Cache-Control': 'no-store' },
    })).data
  } catch (error) {
    throw new Error(detail(error, '读取网页地图配置失败'))
  }
}

export async function healthCheck(): Promise<HealthResponse> {
  return (await apiClient.get<HealthResponse>('/health')).data
}

export async function getAppCapabilities(): Promise<AppCapabilities> {
  const health = await healthCheck()
  return {
    audit_enabled: health.capabilities?.audit_enabled === true,
    restaurant_enabled: health.capabilities?.restaurant_enabled === true,
    ticket_enabled: health.capabilities?.ticket_enabled === true,
    readiness_enabled: health.capabilities?.readiness_enabled === true,
    hotel_thin_flow_enabled: health.capabilities?.hotel_thin_flow_enabled === true,
  }
}

export type KnowledgeStatus = 'received' | 'processing' | 'review_required' | 'published' | 'failed' | 'recycled'

export interface KnowledgeItemSummary {
  id: string
  input_type: 'text' | 'images'
  source_url?: string
  city_hint?: string
  status: KnowledgeStatus
  failure_code?: string
  deleted_at?: string
  purge_after?: string
  created_at: string
  updated_at: string
}

export interface KnowledgeClaim {
  id: string
  entity_type: string
  canonical_name: string
  city?: string
  predicate: string
  value_json: string
  evidence_text: string
  fact_type: 'soft' | 'hard'
  policy_status: string
  review_reason?: string
  current_decision?: string
}

export interface KnowledgeDetail {
  item: KnowledgeItemSummary & { original_text?: string; user_note?: string; failure_message?: string }
  jobs: Array<{ id: string; job_type: string; status: string; attempt_count: number; max_attempts: number; error_code?: string }>
  assets: Array<{ id: string; sequence_no: number; url: string; mime_type: string; byte_size: number; pixel_width: number; pixel_height: number }>
  claims: KnowledgeClaim[]
}

export async function createTextKnowledge(payload: { text: string; source_url?: string; city_hint?: string; user_note?: string }) {
  try { return (await apiClient.post('/api/knowledge/items/text', payload)).data as { item_id: string; status: string; duplicate: boolean } }
  catch (error) { throw new Error(detail(error, '保存资料失败')) }
}

export async function createImageKnowledge(form: FormData) {
  try {
    return (await apiClient.post('/api/knowledge/items/images', form, {
      headers: { 'Content-Type': 'multipart/form-data' }
    })).data as { item_id: string; status: string; duplicate: boolean }
  } catch (error) { throw new Error(detail(error, '上传截图失败')) }
}

export async function listKnowledge(params: Record<string, string | number | undefined> = {}) {
  return (await apiClient.get('/api/knowledge/items', { params })).data as {
    items: KnowledgeItemSummary[]; total: number; page: number; page_size: number
  }
}

export async function getKnowledgeItem(id: string): Promise<KnowledgeDetail> {
  return (await apiClient.get(`/api/knowledge/items/${encodeURIComponent(id)}`)).data
}

export async function recycleKnowledgeItem(id: string) {
  return (await apiClient.delete(`/api/knowledge/items/${encodeURIComponent(id)}`)).data
}

export async function restoreKnowledgeItem(id: string) {
  return (await apiClient.post(`/api/knowledge/items/${encodeURIComponent(id)}/restore`)).data
}

export async function retryKnowledgeItem(id: string) {
  return (await apiClient.post(`/api/knowledge/items/${encodeURIComponent(id)}/retry`)).data
}

export async function listKnowledgeReviews() {
  return (await apiClient.get('/api/knowledge/reviews')).data as { claims: KnowledgeClaim[] }
}

export async function decideKnowledgeClaim(id: string, payload: { decision: string; decided_value?: unknown; reason?: string }) {
  return (await apiClient.post(`/api/knowledge/claims/${encodeURIComponent(id)}/decisions`, payload)).data
}

const hotelCall = async <T>(operation: () => Promise<{ data: T }>, fallback: string): Promise<T> => {
  try { return (await operation()).data }
  catch (error) { throw new Error(detail(error, fallback)) }
}

/** Thin-flow facade: one aggregate GET plus the seven small write boundaries. */
export async function createHotelFlow(
  tripId: string,
  idempotencyKey = createIdempotencyKey('hotel-flow'),
): Promise<HotelThinFlowCreateResponse> {
  return hotelCall(
    () => apiClient.post(
      `/api/trips/${encodeURIComponent(tripId)}/hotel-flow`,
      {},
      { headers: { 'Idempotency-Key': idempotencyKey } },
    ),
    '创建酒店流程失败',
  )
}

export async function getHotelFlow(sessionId: string): Promise<HotelThinFlow> {
  return hotelCall(
    () => apiClient.get(`/api/hotel-flow/${encodeURIComponent(sessionId)}`),
    '读取酒店流程失败',
  )
}

export async function selectHotelArea(
  sessionId: string,
  payload: HotelThinFlowAreaSelectionRequest,
  idempotencyKey = createIdempotencyKey('hotel-area-selection'),
): Promise<HotelThinFlowAreaSelectionResponse> {
  return hotelCall(
    () => apiClient.post(
      `/api/hotel-flow/${encodeURIComponent(sessionId)}/area-selection`,
      payload,
      { headers: { 'Idempotency-Key': idempotencyKey } },
    ),
    '选择住宿区域失败',
  )
}

export async function uploadHotelListImages(
  sessionId: string,
  files: File[],
  sourcePlatform: HotelThinSourcePlatform,
  capturedAt: string,
  rankingPreference: HotelThinFlowRankingPreference = 'balanced',
  idempotencyKey = createIdempotencyKey('hotel-list-upload'),
): Promise<HotelThinFlowListImagesResponse> {
  const form = new FormData()
  files.forEach(file => form.append('files', file, file.name))
  form.append('source_platform', sourcePlatform)
  form.append('captured_at', capturedAt)
  form.append('ranking_preference', rankingPreference)
  return hotelCall(
    () => apiClient.post(
      `/api/hotel-flow/${encodeURIComponent(sessionId)}/list-images`,
      form,
      { headers: { 'Content-Type': 'multipart/form-data', 'Idempotency-Key': idempotencyKey } },
    ),
    '上传酒店列表失败',
  )
}

export async function editHotelNames(
  sessionId: string,
  payload: HotelThinFlowNamesEditRequest,
  idempotencyKey = createIdempotencyKey('hotel-name-edit'),
): Promise<HotelThinFlowNamesEditResponse> {
  return hotelCall(
    () => apiClient.patch(
      `/api/hotel-flow/${encodeURIComponent(sessionId)}/names`,
      payload,
      { headers: { 'Idempotency-Key': idempotencyKey } },
    ),
    '编辑酒店名称失败',
  )
}

export async function confirmHotelNames(
  sessionId: string,
  payload: HotelThinFlowConfirmNamesRequest,
  idempotencyKey = createIdempotencyKey('hotel-name-confirm'),
): Promise<HotelThinFlowConfirmNamesResponse> {
  return hotelCall(
    () => apiClient.post(
      `/api/hotel-flow/${encodeURIComponent(sessionId)}/confirm-names`,
      payload,
      { headers: { 'Idempotency-Key': idempotencyKey } },
    ),
    '确认酒店名称失败',
  )
}

export async function retryHotelEnrichment(
  sessionId: string,
  payload: HotelThinFlowConfirmNamesRequest,
  idempotencyKey = createIdempotencyKey('hotel-enrichment-retry'),
): Promise<HotelThinFlowRetryEnrichmentResponse> {
  return hotelCall(
    () => apiClient.post(
      `/api/hotel-flow/${encodeURIComponent(sessionId)}/retry-enrichment`,
      payload,
      { headers: { 'Idempotency-Key': idempotencyKey } },
    ),
    '重新整理酒店候选失败',
  )
}

export async function selectFinalHotel(
  sessionId: string,
  payload: HotelThinFlowFinalHotelRequest,
  idempotencyKey = createIdempotencyKey('hotel-final-selection'),
): Promise<HotelThinFlowFinalHotelResponse> {
  return hotelCall(
    () => apiClient.post(
      `/api/hotel-flow/${encodeURIComponent(sessionId)}/final-hotel`,
      payload,
      { headers: { 'Idempotency-Key': idempotencyKey } },
    ),
    '选择最终酒店失败',
  )
}

// Explicit thin-flow aliases keep call sites self-documenting while the
// shorter names above match the existing hotel service naming convention.
export const createHotelThinFlow = createHotelFlow
export const getHotelThinFlow = getHotelFlow
export const selectHotelThinArea = selectHotelArea
export const uploadHotelThinListImages = uploadHotelListImages
export const editHotelThinNames = editHotelNames
export const confirmHotelThinNames = confirmHotelNames
export const selectHotelThinFinalHotel = selectFinalHotel

export async function createHotelSession(tripId: string, payload: HotelSearchContext, key: string) {
  return hotelCall<{ session_id: string; trip_version_id: string; status: string; reused: boolean }>(
    () => apiClient.post(`/api/trips/${encodeURIComponent(tripId)}/hotel-sessions`, payload, { headers: { 'Idempotency-Key': key } }),
    '创建酒店搜索失败'
  )
}

export async function getHotelSession(id: string): Promise<HotelSession> {
  return hotelCall(() => apiClient.get(`/api/hotel-sessions/${encodeURIComponent(id)}`), '读取酒店搜索失败')
}

export async function cancelHotelSession(id: string) {
  return hotelCall(() => apiClient.post(`/api/hotel-sessions/${encodeURIComponent(id)}/cancel`), '取消酒店搜索失败')
}

export async function createHotelTextImport(sessionId: string, payload: Record<string, unknown>) {
  return hotelCall<{ import_id: string; status: string }>(
    () => apiClient.post(`/api/hotel-sessions/${encodeURIComponent(sessionId)}/imports/text`, payload),
    '保存酒店资料失败'
  )
}

export async function createHotelImageImport(sessionId: string, form: FormData) {
  return hotelCall<{ import_id: string; status: string }>(
    () => apiClient.post(`/api/hotel-sessions/${encodeURIComponent(sessionId)}/imports/images`, form, { headers: { 'Content-Type': 'multipart/form-data' } }),
    '上传酒店截图失败'
  )
}

export async function getHotelImport(id: string): Promise<HotelImportDetail> {
  return hotelCall(() => apiClient.get(`/api/hotel-imports/${encodeURIComponent(id)}`), '读取酒店资料失败')
}

export async function confirmHotelImport(id: string, payload: Record<string, unknown>, key: string) {
  return hotelCall<{ snapshot_ids: string[]; review_required: number[]; excluded: number[] }>(
    () => apiClient.post(`/api/hotel-imports/${encodeURIComponent(id)}/confirm`, payload, { headers: { 'Idempotency-Key': key } }),
    '确认酒店报价失败'
  )
}

export async function createHotelDecision(sessionId: string, payload: Record<string, unknown>, key: string) {
  return hotelCall<{ decision_id: string; status: string; reused: boolean }>(
    () => apiClient.post(`/api/hotel-sessions/${encodeURIComponent(sessionId)}/decisions`, payload, { headers: { 'Idempotency-Key': key } }),
    '创建酒店决策失败'
  )
}

export async function getHotelDecision(id: string): Promise<HotelDecisionDetail> {
  return hotelCall(() => apiClient.get(`/api/hotel-decisions/${encodeURIComponent(id)}`), '读取酒店决策失败')
}

export async function createHotelListBatch(sessionId:string,form:FormData){return hotelCall<{batch_id:string;status:string}>(()=>apiClient.post(`/api/hotel-sessions/${encodeURIComponent(sessionId)}/list-batches/images`,form,{headers:{'Content-Type':'multipart/form-data'}}),'上传酒店列表失败')}
export async function getHotelListBatch(id:string):Promise<HotelListBatch>{return hotelCall(()=>apiClient.get(`/api/hotel-list-batches/${encodeURIComponent(id)}`),'读取列表批次失败')}
export async function getHotelListCandidates(id:string):Promise<HotelListCandidate[]>{return (await apiClient.get(`/api/hotel-list-batches/${encodeURIComponent(id)}/candidates`)).data.items}
export async function acceptHotelListPartial(id:string,digest:string){return (await apiClient.post(`/api/hotel-list-batches/${encodeURIComponent(id)}/accept-partial`,{expected_digest:digest})).data}
export async function retryHotelListBatch(id:string,key:string){return (await apiClient.post(`/api/hotel-list-batches/${encodeURIComponent(id)}/retry`,null,{headers:{'Idempotency-Key':key}})).data}
export async function retryHotelMeals(sessionId:string){return (await apiClient.post(`/api/hotel-flow/${encodeURIComponent(sessionId)}/retry-meals`,{})).data}
export async function resolveHotelListIssue(id:string,resolution:Record<string,unknown>={},propertyId?:string,dismissed=false){return (await apiClient.post(`/api/hotel-list-issues/${encodeURIComponent(id)}/resolve`,{resolution,dismissed,property_id:propertyId})).data}
export async function supplementHotelListIssue(id:string,file:File){const form=new FormData();form.append('file',file);return (await apiClient.post(`/api/hotel-list-issues/${encodeURIComponent(id)}/supplements`,form,{headers:{'Content-Type':'multipart/form-data'}})).data}
export async function getLatestHotelShortlist(batchId:string):Promise<HotelShortlist|null>{const data=(await apiClient.get(`/api/hotel-list-batches/${encodeURIComponent(batchId)}/shortlists/latest`)).data;return data?.id?data:null}
export async function confirmHotelShortlist(id:string,digest:string,key:string){return (await apiClient.post(`/api/hotel-shortlists/${encodeURIComponent(id)}/confirm`,{expected_digest:digest},{headers:{'Idempotency-Key':key}})).data}
export async function replaceHotelShortlist(id:string,payload:Record<string,unknown>){return (await apiClient.post(`/api/hotel-shortlists/${encodeURIComponent(id)}/replace`,payload)).data}
export async function getHotelShortlistProgress(id:string){return (await apiClient.get(`/api/hotel-shortlists/${encodeURIComponent(id)}/progress`)).data}
export async function createLinkedHotelDetailText(id:string,candidateId:string,payload:Record<string,unknown>){return (await apiClient.post(`/api/hotel-shortlists/${encodeURIComponent(id)}/candidates/${encodeURIComponent(candidateId)}/detail-imports/text`,payload)).data}
export async function createLinkedHotelDetailImages(id:string,candidateId:string,form:FormData){return (await apiClient.post(`/api/hotel-shortlists/${encodeURIComponent(id)}/candidates/${encodeURIComponent(candidateId)}/detail-imports/images`,form,{headers:{'Content-Type':'multipart/form-data'}})).data}
export async function adoptHotelShortlist(id:string,digest:string,key:string){return (await apiClient.post(`/api/hotel-shortlists/${encodeURIComponent(id)}/adopt`,{expected_digest:digest},{headers:{'Idempotency-Key':key}})).data}

export async function cancelHotelDecision(id: string) {
  return hotelCall(() => apiClient.post(`/api/hotel-decisions/${encodeURIComponent(id)}/cancel`), '取消酒店决策失败')
}

export async function listHotelReviews(): Promise<HotelReviewIssue[]> {
  return hotelCall(() => apiClient.get('/api/hotel-reviews'), '读取酒店审核失败')
}

export async function resolveHotelReview(id: string, payload: Record<string, unknown>) {
  return hotelCall(() => apiClient.post(`/api/hotel-reviews/${encodeURIComponent(id)}/resolve`, payload), '提交酒店审核失败')
}

export default apiClient
