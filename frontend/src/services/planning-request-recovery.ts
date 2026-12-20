import { createIdempotencyKey } from '../utils/idempotency.ts'
import { clonePlanningRequestSummary, PendingRecordStoreError, PlanningRequestPendingStore } from '../planning/planning-request-store.ts'
import type { PendingRecordRead, StorageLike } from '../planning/planning-request-store.ts'
import type { PlanningRequestBody, PlanningRequestDTO, PlanningRequestListDTO, PlanningRequestPendingRecord, PlanningRequestStatus, PlanningRequestSummary } from '../types/planning-requests.ts'
import type { TripPlanResponse } from '../types/index.ts'

export type PlanningCapability = 'async' | 'disabled' | 'legacy' | 'unknown'

export type PlanningRecoveryErrorCode =
  | 'invalid_request'
  | 'request_too_large'
  | 'capability_unknown'
  | 'worker_disabled'
  | 'pending_exists'
  | 'pending_unrecognized'
  | 'storage_unavailable'
  | 'request_replaced'
  | 'confirmation_required'
  | 'original_body_unavailable'
  | 'aborted'
  | 'outcome_unknown'
  | 'conflict'
  | 'invalid_response'
  | 'request_not_found'
  | 'result_not_available'

export class PlanningRecoveryError extends Error {
  readonly code: PlanningRecoveryErrorCode
  readonly httpStatus?: number

  constructor(code: PlanningRecoveryErrorCode, httpStatus?: number) {
    super(`Planning request could not continue safely: ${code}`)
    this.name = 'PlanningRecoveryError'
    this.code = code
    this.httpStatus = httpStatus
  }
}

export interface PlanningRequestApi {
  healthCheck(): Promise<unknown>
  createPlanningRequest(body: PlanningRequestBody, key: string): Promise<unknown>
  getPlanningRequestByKey(key: string): Promise<unknown>
  getPlanningRequest(requestId: string): Promise<unknown>
  listRecentPlanningRequests(limit: number): Promise<unknown>
  getPlanningRequestResult(requestId: string): Promise<TripPlanResponse>
  generateTripPlan(body: PlanningRequestBody): Promise<TripPlanResponse>
}

export type PlanningStartResult =
  | { mode: 'legacy'; result: TripPlanResponse }
  | { mode: 'async'; request: PlanningRequestDTO }

export type RecoverPendingResult =
  | { kind: 'none' }
  | { kind: 'aborted' }
  | { kind: 'unrecognized'; reason: 'unsupported_schema' | 'invalid_record' | 'invalid_json' }
  | { kind: 'storage_unavailable' }
  | { kind: 'unknown'; pending: PlanningRequestPendingRecord; reason: 'network' | 'not_found' | 'invalid_response' | 'server_mismatch' | 'superseded' }
  | { kind: 'request'; pending: PlanningRequestPendingRecord; request: PlanningRequestDTO; persistence: 'saved' | 'failed' }

export type PlanningPollResult =
  | { kind: 'terminal'; request: PlanningRequestDTO }
  | { kind: 'unknown'; reason: 'network' | 'invalid_response' | 'exhausted' | 'storage' | 'superseded' | 'server_mismatch' }
  | { kind: 'aborted' }

const BODY_MAX_BYTES = 32 * 1024
const TERMINAL_STATUSES = new Set<PlanningRequestStatus>(['succeeded', 'failed', 'interrupted', 'cancelled'])
const INITIAL_POLL_DELAYS_MS = [500, 1_000, 2_000, 4_000, 8_000, 15_000] as const
const DEFAULT_POLL_ATTEMPTS = 45
const DEFAULT_POLL_DELAY_CEILING_MS = 30_000

function isObject(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value)
}

function hasText(value: unknown): value is string {
  return typeof value === 'string' && value.length > 0
}

function isNullableText(value: unknown): value is string | null {
  return value === null || typeof value === 'string'
}

function hasExactKeys(value: Record<string, unknown>, expected: readonly string[]): boolean {
  const keys = Object.keys(value).sort()
  const wanted = [...expected].sort()
  return keys.length === wanted.length && keys.every((key, index) => key === wanted[index])
}

const SUMMARY_KEYS = ['city', 'start_date', 'end_date', 'travel_days', 'transportation', 'accommodation', 'preferences'] as const
const REQUEST_KEYS = [
  'schema_version', 'request_id', 'job_id', 'status', 'server_id', 'request_hash', 'request_summary',
  'planning_run_id', 'trip_id', 'trip_version_id', 'version_no', 'result_available', 'error_code',
  'created_at', 'updated_at', 'started_at', 'finished_at',
] as const

function parseSummary(value: unknown): PlanningRequestSummary | null {
  if (!isObject(value) || !hasExactKeys(value, SUMMARY_KEYS)) return null
  if (typeof value.city !== 'string' || typeof value.start_date !== 'string' || typeof value.end_date !== 'string') return null
  if (typeof value.travel_days !== 'number' || !Number.isInteger(value.travel_days)) return null
  if (typeof value.transportation !== 'string' || typeof value.accommodation !== 'string') return null
  if (!Array.isArray(value.preferences) || !value.preferences.every(item => typeof item === 'string')) return null
  return {
    city: value.city,
    start_date: value.start_date,
    end_date: value.end_date,
    travel_days: value.travel_days,
    transportation: value.transportation,
    accommodation: value.accommodation,
    preferences: [...value.preferences],
  }
}

/** Strictly accepts the frozen schema and returns a fresh allow-listed DTO. */
export function parsePlanningRequestDTO(value: unknown): PlanningRequestDTO | null {
  if (!isObject(value) || !hasExactKeys(value, REQUEST_KEYS) || value.schema_version !== 1) return null
  const statusValues: PlanningRequestStatus[] = ['queued', 'running', 'succeeded', 'failed', 'interrupted', 'cancelled']
  const requestSummary = parseSummary(value.request_summary)
  if (!requestSummary) return null
  if (!hasText(value.request_id) || !hasText(value.job_id) || !hasText(value.server_id)) return null
  if (typeof value.request_hash !== 'string' || !/^[0-9a-f]{64}$/i.test(value.request_hash)) return null
  if (typeof value.status !== 'string' || !statusValues.includes(value.status as PlanningRequestStatus)) return null
  if (!isNullableText(value.planning_run_id) || !isNullableText(value.trip_id) || !isNullableText(value.trip_version_id)) return null
  if (value.version_no !== null && (typeof value.version_no !== 'number' || !Number.isInteger(value.version_no))) return null
  if (typeof value.result_available !== 'boolean' || !isNullableText(value.error_code)) return null
  if (!hasText(value.created_at) || !hasText(value.updated_at)) return null
  if (!isNullableText(value.started_at) || !isNullableText(value.finished_at)) return null
  return {
    schema_version: 1,
    request_id: value.request_id,
    job_id: value.job_id,
    status: value.status as PlanningRequestStatus,
    server_id: value.server_id,
    request_hash: value.request_hash,
    request_summary: requestSummary,
    planning_run_id: value.planning_run_id,
    trip_id: value.trip_id,
    trip_version_id: value.trip_version_id,
    version_no: value.version_no as number | null,
    result_available: value.result_available,
    error_code: value.error_code,
    created_at: value.created_at,
    updated_at: value.updated_at,
    started_at: value.started_at,
    finished_at: value.finished_at,
  }
}

export function parsePlanningRequestListDTO(value: unknown): PlanningRequestListDTO | null {
  if (!isObject(value) || !hasExactKeys(value, ['schema_version', 'requests', 'limit']) || value.schema_version !== 1) return null
  if (typeof value.limit !== 'number' || !Number.isInteger(value.limit) || value.limit < 1 || value.limit > 20) return null
  if (!Array.isArray(value.requests) || value.requests.length > 20) return null
  const requests = value.requests.map(parsePlanningRequestDTO)
  if (requests.some(request => request === null)) return null
  return { schema_version: 1, requests: requests as PlanningRequestDTO[], limit: value.limit }
}

export function classifyPlanningCapability(health: unknown): PlanningCapability {
  if (!isObject(health)
    || !hasText(health.status)
    || !hasText(health.service)
    || !hasText(health.version)) return 'unknown'
  if (health.status !== 'healthy' && health.status !== 'ok') return 'unknown'

  if (!Object.prototype.hasOwnProperty.call(health, 'capabilities')) return 'legacy'
  if (!isObject(health.capabilities)) return 'unknown'
  if (!Object.prototype.hasOwnProperty.call(health.capabilities, 'trip_plan_async')) return 'legacy'
  if (health.capabilities.trip_plan_async === true) return 'async'
  if (health.capabilities.trip_plan_async === false) return 'disabled'
  return 'unknown'
}

export function normalizePlanningRequestBody(value: unknown): PlanningRequestBody {
  if (!isObject(value)
    || typeof value.city !== 'string'
    || typeof value.start_date !== 'string'
    || typeof value.end_date !== 'string'
    || typeof value.travel_days !== 'number'
    || !Number.isInteger(value.travel_days)
    || typeof value.transportation !== 'string'
    || typeof value.accommodation !== 'string'
    || !Array.isArray(value.preferences)
    || !value.preferences.every(item => typeof item === 'string')
    || typeof value.free_text_input !== 'string') {
    throw new PlanningRecoveryError('invalid_request')
  }

  const normalized: PlanningRequestBody = {
    city: value.city,
    start_date: value.start_date,
    end_date: value.end_date,
    travel_days: value.travel_days,
    transportation: value.transportation,
    accommodation: value.accommodation,
    preferences: [...value.preferences] as string[],
    free_text_input: value.free_text_input,
  }
  const encoded = new TextEncoder().encode(JSON.stringify(normalized))
  if (encoded.byteLength > BODY_MAX_BYTES) throw new PlanningRecoveryError('request_too_large')
  Object.freeze(normalized.preferences)
  return Object.freeze(normalized)
}

export function summarizePlanningRequest(body: PlanningRequestBody): PlanningRequestSummary {
  return {
    city: body.city,
    start_date: body.start_date,
    end_date: body.end_date,
    travel_days: body.travel_days,
    transportation: body.transportation,
    accommodation: body.accommodation,
    preferences: [...body.preferences],
  }
}

function responseStatus(error: unknown): number | undefined {
  if (!isObject(error)) return undefined
  const response = error.response
  if (!isObject(response) || typeof response.status !== 'number') return undefined
  return response.status
}

function storageError(error: unknown): PlanningRecoveryError {
  if (error instanceof PendingRecordStoreError && error.code === 'pending_already_exists') {
    return new PlanningRecoveryError('pending_exists')
  }
  if (error instanceof PendingRecordStoreError && error.code === 'pending_key_mismatch') {
    return new PlanningRecoveryError('pending_exists')
  }
  if (error instanceof PendingRecordStoreError && error.code === 'unrecognized_record') {
    return new PlanningRecoveryError('pending_unrecognized')
  }
  if (error instanceof PendingRecordStoreError && error.code === 'explicit_acknowledgement_required') {
    return new PlanningRecoveryError('confirmation_required')
  }
  if (error instanceof PendingRecordStoreError && error.code === 'stale_unrecognized_record') {
    return new PlanningRecoveryError('request_replaced')
  }
  return new PlanningRecoveryError('storage_unavailable')
}

function readErrorState(read: PendingRecordRead): PlanningRecoveryError | null {
  if (read.kind === 'unavailable') return new PlanningRecoveryError('storage_unavailable')
  if (read.kind === 'unrecognized') return new PlanningRecoveryError('pending_unrecognized')
  if (read.kind === 'pending') return new PlanningRecoveryError('pending_exists')
  return null
}

function pendingFromDTO(previous: PlanningRequestPendingRecord, request: PlanningRequestDTO): PlanningRequestPendingRecord {
  return {
    schema_version: 1,
    key: previous.key,
    request_id: request.request_id,
    server_id: request.server_id,
    request_summary: clonePlanningRequestSummary(request.request_summary),
    saved_at: previous.saved_at,
  }
}

type PendingUpdateOutcome =
  | { kind: 'saved'; pending: PlanningRequestPendingRecord }
  | { kind: 'read_failed' }
  | { kind: 'write_failed' }
  | { kind: 'replaced' }
  | { kind: 'identity_mismatch' }
  | { kind: 'invalid' }

function matchesPendingIntent(current: PendingRecordRead, expected: PlanningRequestPendingRecord): current is { kind: 'pending'; value: PlanningRequestPendingRecord } {
  if (current.kind !== 'pending' || current.value.key !== expected.key) return false
  if (expected.request_id && current.value.request_id !== expected.request_id) return false
  if (expected.server_id && current.value.server_id !== expected.server_id) return false
  return true
}

function requestMatchesPending(request: PlanningRequestDTO, pending: PlanningRequestPendingRecord): boolean {
  return (!pending.request_id || pending.request_id === request.request_id)
    && (!pending.server_id || pending.server_id === request.server_id)
}

function isTerminal(status: PlanningRequestStatus): boolean {
  return TERMINAL_STATUSES.has(status)
}

export interface PlanningRequestRecoveryOptions {
  api: PlanningRequestApi
  storage: StorageLike
  createKey?: () => string
  now?: () => Date
}

/**
 * Web-only coordinator for the recoverable planning API. It has no module-load
 * side effects; native M0-M4 flows remain local unless a caller explicitly uses it.
 */
export class PlanningRequestRecoveryService {
  private readonly options: PlanningRequestRecoveryOptions
  private readonly pendingStore: PlanningRequestPendingStore
  private readonly createKey: () => string
  private readonly now: () => Date
  private original: { key: string; body: PlanningRequestBody } | null = null
  private unrecognizedSnapshot: string | null = null

  constructor(options: PlanningRequestRecoveryOptions) {
    this.options = options
    this.pendingStore = new PlanningRequestPendingStore(options.storage)
    this.createKey = options.createKey ?? (() => createIdempotencyKey('trip-plan'))
    this.now = options.now ?? (() => new Date())
  }

  async start(value: unknown, signal?: AbortSignal): Promise<PlanningStartResult> {
    const existing = this.pendingStore.read()
    const blocked = readErrorState(existing)
    if (blocked) throw blocked

    const body = normalizePlanningRequestBody(value)
    let health: unknown
    try {
      health = await this.options.api.healthCheck()
    } catch {
      if (signal?.aborted) throw new PlanningRecoveryError('aborted')
      throw new PlanningRecoveryError('capability_unknown')
    }
    if (signal?.aborted) throw new PlanningRecoveryError('aborted')
    const capability = classifyPlanningCapability(health)
    if (capability === 'unknown') throw new PlanningRecoveryError('capability_unknown')
    if (capability === 'disabled') throw new PlanningRecoveryError('worker_disabled')
    if (capability === 'legacy') {
      const result = await this.options.api.generateTripPlan(body)
      if (signal?.aborted) throw new PlanningRecoveryError('aborted')
      return { mode: 'legacy', result }
    }

    const key = this.createKey()
    const pending: PlanningRequestPendingRecord = {
      schema_version: 1,
      key,
      request_id: null,
      server_id: null,
      request_summary: summarizePlanningRequest(body),
      saved_at: this.now().toISOString(),
    }
    try {
      this.pendingStore.create(pending)
    } catch (error) {
      this.original = null
      throw storageError(error)
    }
    this.original = { key, body }
    return { mode: 'async', request: await this.postFixedRequest(pending, body, signal) }
  }

  /** Explicitly re-send only the original in-memory snapshot and its original key. */
  async retryOriginal(signal?: AbortSignal): Promise<PlanningRequestDTO> {
    if (!this.original) throw new PlanningRecoveryError('original_body_unavailable')
    const current = this.pendingStore.read()
    if (current.kind !== 'pending') {
      throw current.kind === 'unavailable'
        ? new PlanningRecoveryError('storage_unavailable')
        : new PlanningRecoveryError('pending_unrecognized')
    }
    if (current.value.key !== this.original.key) throw new PlanningRecoveryError('original_body_unavailable')
    return this.postFixedRequest(current.value, this.original.body, signal)
  }

  /** Query only; never creates or replays a request after a reload. */
  async recoverPending(signal?: AbortSignal): Promise<RecoverPendingResult> {
    if (signal?.aborted) return { kind: 'aborted' }
    const current = this.pendingStore.read()
    if (current.kind === 'empty') return { kind: 'none' }
    if (current.kind === 'unavailable') return { kind: 'storage_unavailable' }
    if (current.kind === 'unrecognized') return { kind: 'unrecognized', reason: current.reason }

    const pending = current.value
    let raw: unknown
    try {
      raw = pending.request_id
        ? await this.options.api.getPlanningRequest(pending.request_id)
        : await this.options.api.getPlanningRequestByKey(pending.key)
    } catch (error) {
      if (signal?.aborted) return { kind: 'aborted' }
      const currentState = this.currentMarkerState(pending)
      if (currentState === 'storage') return { kind: 'storage_unavailable' }
      if (currentState === 'superseded') return { kind: 'unknown', pending, reason: 'superseded' }
      return {
        kind: 'unknown',
        pending,
        reason: responseStatus(error) === 404 ? 'not_found' : 'network',
      }
    }

    if (signal?.aborted) return { kind: 'aborted' }
    const currentState = this.currentMarkerState(pending)
    if (currentState === 'storage') return { kind: 'storage_unavailable' }
    if (currentState === 'superseded') return { kind: 'unknown', pending, reason: 'superseded' }

    const request = parsePlanningRequestDTO(raw)
    if (!request) return { kind: 'unknown', pending, reason: 'invalid_response' }
    if (!requestMatchesPending(request, pending)) {
      return { kind: 'unknown', pending, reason: 'server_mismatch' }
    }

    const persisted = this.persistCurrentRequest(pending, request)
    if (persisted.kind === 'saved') {
      return { kind: 'request', pending: persisted.pending, request, persistence: 'saved' }
    }
    if (persisted.kind === 'write_failed') return { kind: 'request', pending, request, persistence: 'failed' }
    if (persisted.kind === 'read_failed') return { kind: 'storage_unavailable' }
    if (persisted.kind === 'identity_mismatch') return { kind: 'unknown', pending, reason: 'server_mismatch' }
    if (persisted.kind === 'replaced') return { kind: 'unknown', pending, reason: 'superseded' }
    return { kind: 'unknown', pending, reason: 'invalid_response' }
  }

  async recentRequests(): Promise<PlanningRequestDTO[]> {
    const raw = await this.options.api.listRecentPlanningRequests(10)
    const parsed = parsePlanningRequestListDTO(raw)
    if (!parsed) throw new PlanningRecoveryError('invalid_response')
    return parsed.requests
  }

  async resultFor(request: PlanningRequestDTO): Promise<TripPlanResponse> {
    if (request.status !== 'succeeded' || !request.result_available) {
      throw new PlanningRecoveryError('result_not_available')
    }
    return this.options.api.getPlanningRequestResult(request.request_id)
  }

  abandonPending(key: string, acknowledgeItMayStillRun: boolean): void {
    try {
      this.pendingStore.clear(key, acknowledgeItMayStillRun)
      if (this.original?.key === key) this.original = null
    } catch (error) {
      throw storageError(error)
    }
  }

  /** Capture the current unrecognized bytes privately before showing a confirmation. */
  prepareUnrecognizedMarkerDiscard():
    | { kind: 'ready'; reason: 'unsupported_schema' | 'invalid_record' | 'invalid_json' }
    | { kind: 'not_unrecognized' } {
    const snapshot = this.pendingStore.captureUnrecognizedSnapshot()
    this.unrecognizedSnapshot = snapshot?.raw ?? null
    return snapshot ? { kind: 'ready', reason: snapshot.reason } : { kind: 'not_unrecognized' }
  }

  /** Only discards the local marker; it does not cancel or modify any server request. */
  abandonUnrecognizedLocalMarker(acknowledgeOnlyLocalMarkerWillBeDiscarded: boolean): void {
    if (this.unrecognizedSnapshot === null) throw new PlanningRecoveryError('confirmation_required')
    try {
      this.pendingStore.clearUnrecognized(this.unrecognizedSnapshot, acknowledgeOnlyLocalMarkerWillBeDiscarded)
      this.unrecognizedSnapshot = null
      this.original = null
    } catch (error) {
      throw storageError(error)
    }
  }

  async pollPending(
    signal: AbortSignal,
    onUpdate: (request: PlanningRequestDTO) => void,
    options: PlanningPollOptions = {},
  ): Promise<PlanningPollResult> {
    const current = this.pendingStore.read()
    if (current.kind !== 'pending' || !current.value.request_id) {
      return current.kind === 'unavailable' || current.kind === 'unrecognized'
        ? { kind: 'unknown', reason: 'storage' }
        : { kind: 'unknown', reason: 'exhausted' }
    }
    const pending = current.value
    const requestId = pending.request_id
    if (!requestId) return { kind: 'unknown', reason: 'exhausted' }
    let storageFailed = false
    let superseded = false
    let identityMismatch = false
    let invalidResponse = false
    const outcome = await pollPlanningRequest(
      requestId,
      requestId => this.options.api.getPlanningRequest(requestId),
      request => {
        if (signal.aborted) return false
        if (!requestMatchesPending(request, pending)) {
          identityMismatch = true
          return false
        }
        const updated = this.persistCurrentRequest(pending, request)
        if (updated.kind === 'replaced') {
          superseded = true
          return false
        }
        if (updated.kind === 'identity_mismatch') {
          identityMismatch = true
          return false
        }
        if (updated.kind === 'invalid') {
          invalidResponse = true
          return false
        }
        if (updated.kind !== 'saved') {
          storageFailed = true
          return false
        }
        if (!signal.aborted) onUpdate(request)
        return !signal.aborted
      },
      signal,
      options,
    )
    if (storageFailed) return { kind: 'unknown', reason: 'storage' }
    if (superseded) return { kind: 'unknown', reason: 'superseded' }
    if (identityMismatch) return { kind: 'unknown', reason: 'server_mismatch' }
    if (invalidResponse) return { kind: 'unknown', reason: 'invalid_response' }
    return outcome
  }

  private async postFixedRequest(
    pending: PlanningRequestPendingRecord,
    body: PlanningRequestBody,
    signal?: AbortSignal,
  ): Promise<PlanningRequestDTO> {
    if (signal?.aborted) throw new PlanningRecoveryError('aborted')
    let raw: unknown
    try {
      raw = await this.options.api.createPlanningRequest(body, pending.key)
    } catch (error) {
      if (signal?.aborted) throw new PlanningRecoveryError('aborted')
      const markerState = this.currentMarkerState(pending)
      if (markerState === 'storage') throw new PlanningRecoveryError('storage_unavailable')
      if (markerState === 'superseded') throw new PlanningRecoveryError('request_replaced')
      const status = responseStatus(error)
      if (status === 409) throw new PlanningRecoveryError('conflict', status)
      // A sent async POST can have committed even when its response is lost.
      throw new PlanningRecoveryError('outcome_unknown', status)
    }

    if (signal?.aborted) throw new PlanningRecoveryError('aborted')
    const markerState = this.currentMarkerState(pending)
    if (markerState === 'storage') throw new PlanningRecoveryError('storage_unavailable')
    if (markerState === 'superseded') throw new PlanningRecoveryError('request_replaced')
    const request = parsePlanningRequestDTO(raw)
    if (!request) throw new PlanningRecoveryError('outcome_unknown')
    if (!requestMatchesPending(request, pending)) throw new PlanningRecoveryError('outcome_unknown')
    const persisted = this.persistCurrentRequest(pending, request)
    if (persisted.kind === 'saved') return request
    if (persisted.kind === 'write_failed' || persisted.kind === 'read_failed') {
      throw new PlanningRecoveryError('storage_unavailable')
    }
    if (persisted.kind === 'replaced') throw new PlanningRecoveryError('request_replaced')
    if (persisted.kind === 'identity_mismatch') throw new PlanningRecoveryError('outcome_unknown')
    throw new PlanningRecoveryError('invalid_response')
  }

  private currentMarkerState(expected: PlanningRequestPendingRecord): 'same' | 'storage' | 'superseded' {
    const current = this.pendingStore.read()
    if (current.kind === 'unavailable') return 'storage'
    return matchesPendingIntent(current, expected) ? 'same' : 'superseded'
  }

  private persistCurrentRequest(
    expected: PlanningRequestPendingRecord,
    request: PlanningRequestDTO,
  ): PendingUpdateOutcome {
    if (!requestMatchesPending(request, expected)) return { kind: 'identity_mismatch' }
    const current = this.pendingStore.read()
    if (current.kind === 'unavailable') return { kind: 'read_failed' }
    if (!matchesPendingIntent(current, expected)) return { kind: 'replaced' }
    if (!requestMatchesPending(request, current.value)) return { kind: 'identity_mismatch' }

    const updated = pendingFromDTO(current.value, request)
    try {
      this.pendingStore.update(updated)
      return { kind: 'saved', pending: updated }
    } catch (error) {
      if (error instanceof PendingRecordStoreError && error.code === 'storage_unavailable') {
        return { kind: 'write_failed' }
      }
      if (error instanceof PendingRecordStoreError
        && ['pending_key_mismatch', 'unrecognized_record', 'pending_already_exists'].includes(error.code)) {
        return { kind: 'replaced' }
      }
      return { kind: 'invalid' }
    }
  }
}

export interface PlanningPollOptions {
  delaysMs?: readonly number[]
  maxAttempts?: number
  maxConsecutiveFailures?: number
  wait?: (milliseconds: number, signal: AbortSignal) => Promise<boolean>
}

export interface PlanningPollTimers {
  setTimeout(callback: () => void, milliseconds: number): ReturnType<typeof setTimeout>
  clearTimeout(timer: ReturnType<typeof setTimeout>): void
}

// Keep Window's receiver bound in browsers; passing the raw method as an
// object property causes an Illegal invocation in Chromium.
const DEFAULT_POLL_TIMERS: PlanningPollTimers = {
  setTimeout: (callback, milliseconds) => globalThis.setTimeout(callback, milliseconds),
  clearTimeout: timer => globalThis.clearTimeout(timer),
}

export function abortableDelay(
  milliseconds: number,
  signal: AbortSignal,
  timers: PlanningPollTimers = DEFAULT_POLL_TIMERS,
): Promise<boolean> {
  if (signal.aborted) return Promise.resolve(false)
  return new Promise(resolve => {
    let settled = false
    let timer: ReturnType<typeof setTimeout>
    const finish = (elapsed: boolean) => {
      if (settled) return
      settled = true
      signal.removeEventListener('abort', onAbort)
      resolve(elapsed)
    }
    const onAbort = () => {
      if (settled) return
      timers.clearTimeout(timer)
      finish(false)
    }
    timer = timers.setTimeout(() => finish(true), milliseconds)
    signal.addEventListener('abort', onAbort, { once: true })
    if (signal.aborted) onAbort()
  })
}

export async function pollPlanningRequest(
  requestId: string,
  read: (requestId: string) => Promise<unknown>,
  onUpdate: (request: PlanningRequestDTO) => void | boolean,
  signal: AbortSignal,
  options: PlanningPollOptions = {},
): Promise<PlanningPollResult> {
  const delays = options.delaysMs ?? INITIAL_POLL_DELAYS_MS
  const maxAttempts = options.maxAttempts ?? (options.delaysMs ? delays.length : DEFAULT_POLL_ATTEMPTS)
  const maxFailures = options.maxConsecutiveFailures ?? 3
  const wait = options.wait ?? abortableDelay
  let consecutiveFailures = 0

  for (let attempt = 0; attempt < maxAttempts; attempt += 1) {
    if (signal.aborted) return { kind: 'aborted' }
    const delay = options.delaysMs
      ? delays[Math.min(attempt, delays.length - 1)] ?? 15_000
      : INITIAL_POLL_DELAYS_MS[attempt] ?? DEFAULT_POLL_DELAY_CEILING_MS
    const shouldContinue = await wait(delay, signal)
    if (!shouldContinue || signal.aborted) return { kind: 'aborted' }

    let raw: unknown
    try {
      raw = await read(requestId)
    } catch {
      consecutiveFailures += 1
      if (consecutiveFailures >= maxFailures) return { kind: 'unknown', reason: 'network' }
      continue
    }
    if (signal.aborted) return { kind: 'aborted' }

    const request = parsePlanningRequestDTO(raw)
    if (!request || request.request_id !== requestId) return { kind: 'unknown', reason: 'invalid_response' }
    consecutiveFailures = 0
    if (onUpdate(request) === false) {
      return signal.aborted ? { kind: 'aborted' } : { kind: 'unknown', reason: 'invalid_response' }
    }
    if (isTerminal(request.status)) return { kind: 'terminal', request }
  }
  return signal.aborted ? { kind: 'aborted' } : { kind: 'unknown', reason: 'exhausted' }
}
