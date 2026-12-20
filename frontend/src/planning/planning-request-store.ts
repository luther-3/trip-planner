import type { PlanningRequestPendingRecord, PlanningRequestSummary } from '../types/planning-requests.ts'

export const PLANNING_REQUEST_PENDING_STORAGE_KEY = 'trip-planner:planning-request-pending:v1'

export interface StorageLike {
  getItem(key: string): string | null
  setItem(key: string, value: string): void
  removeItem(key: string): void
}

export type PendingRecordRead =
  | { kind: 'empty' }
  | { kind: 'pending'; value: PlanningRequestPendingRecord }
  | { kind: 'unrecognized'; reason: 'unsupported_schema' | 'invalid_record' | 'invalid_json' }
  | { kind: 'unavailable' }

export type PendingRecordWriteError =
  | 'storage_unavailable'
  | 'unrecognized_record'
  | 'pending_already_exists'
  | 'pending_key_mismatch'
  | 'explicit_acknowledgement_required'
  | 'stale_unrecognized_record'
  | 'invalid_record'

export class PendingRecordStoreError extends Error {
  readonly code: PendingRecordWriteError

  constructor(code: PendingRecordWriteError) {
    super(`Planning request recovery storage is unavailable: ${code}`)
    this.name = 'PendingRecordStoreError'
    this.code = code
  }
}

const MAX_PENDING_RECORD_BYTES = 64 * 1024
const RECORD_KEYS = [
  'schema_version',
  'key',
  'request_id',
  'server_id',
  'request_summary',
  'saved_at',
] as const
const SUMMARY_KEYS = [
  'city',
  'start_date',
  'end_date',
  'travel_days',
  'transportation',
  'accommodation',
  'preferences',
] as const

function isPlainObject(value: unknown): value is Record<string, unknown> {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) return false
  const prototype = Object.getPrototypeOf(value)
  return prototype === Object.prototype || prototype === null
}

function hasExactKeys(value: Record<string, unknown>, expected: readonly string[]): boolean {
  const keys = Object.keys(value).sort()
  const wanted = [...expected].sort()
  return keys.length === wanted.length && keys.every((key, index) => key === wanted[index])
}

function isText(value: unknown): value is string {
  return typeof value === 'string' && value.length > 0
}

function isSummary(value: unknown): value is PlanningRequestSummary {
  if (!isPlainObject(value) || !hasExactKeys(value, SUMMARY_KEYS)) return false
  return typeof value.city === 'string'
    && typeof value.start_date === 'string'
    && typeof value.end_date === 'string'
    && Number.isInteger(value.travel_days)
    && typeof value.transportation === 'string'
    && typeof value.accommodation === 'string'
    && Array.isArray(value.preferences)
    && value.preferences.every(item => typeof item === 'string')
}

function isPendingRecord(value: unknown): value is PlanningRequestPendingRecord {
  if (!isPlainObject(value) || !hasExactKeys(value, RECORD_KEYS) || value.schema_version !== 1) return false
  if (!isText(value.key) || value.key.length > 128) return false
  if (value.request_id !== null && !isText(value.request_id)) return false
  if (value.server_id !== null && !isText(value.server_id)) return false
  if (typeof value.saved_at !== 'string' || Number.isNaN(Date.parse(value.saved_at))) return false
  if (!isSummary(value.request_summary)) return false
  return new TextEncoder().encode(JSON.stringify(value)).byteLength <= MAX_PENDING_RECORD_BYTES
}

export function clonePlanningRequestSummary(summary: PlanningRequestSummary): PlanningRequestSummary {
  return {
    city: summary.city,
    start_date: summary.start_date,
    end_date: summary.end_date,
    travel_days: summary.travel_days,
    transportation: summary.transportation,
    accommodation: summary.accommodation,
    preferences: [...summary.preferences],
  }
}

/**
 * A deliberately small store: unknown, corrupt, or future-schema bytes are never
 * rewritten or cleared automatically. At most one active request marker is kept.
 */
export class PlanningRequestPendingStore {
  private readonly storage: StorageLike
  private readonly storageKey: string

  constructor(
    storage: StorageLike,
    storageKey = PLANNING_REQUEST_PENDING_STORAGE_KEY,
  ) {
    this.storage = storage
    this.storageKey = storageKey
  }

  read(): PendingRecordRead {
    return this.readWithRaw().read
  }

  create(value: PlanningRequestPendingRecord): void {
    if (!isPendingRecord(value)) throw new PendingRecordStoreError('invalid_record')
    const current = this.read()
    if (current.kind === 'unavailable') throw new PendingRecordStoreError('storage_unavailable')
    if (current.kind === 'unrecognized') throw new PendingRecordStoreError('unrecognized_record')
    if (current.kind === 'pending') throw new PendingRecordStoreError('pending_already_exists')
    this.write(value)
  }

  update(value: PlanningRequestPendingRecord): void {
    if (!isPendingRecord(value)) throw new PendingRecordStoreError('invalid_record')
    const current = this.read()
    if (current.kind === 'unavailable') throw new PendingRecordStoreError('storage_unavailable')
    if (current.kind === 'unrecognized') throw new PendingRecordStoreError('unrecognized_record')
    if (current.kind !== 'pending') throw new PendingRecordStoreError('pending_key_mismatch')
    if (current.value.key !== value.key) throw new PendingRecordStoreError('pending_key_mismatch')
    this.write(value)
  }

  clear(key: string, explicitlyAcknowledgePossibleBackgroundWork: boolean): void {
    if (explicitlyAcknowledgePossibleBackgroundWork !== true) {
      throw new PendingRecordStoreError('explicit_acknowledgement_required')
    }
    const current = this.read()
    if (current.kind === 'unavailable') throw new PendingRecordStoreError('storage_unavailable')
    if (current.kind === 'unrecognized') throw new PendingRecordStoreError('unrecognized_record')
    if (current.kind === 'empty') return
    if (current.value.key !== key) throw new PendingRecordStoreError('pending_key_mismatch')
    try {
      this.storage.removeItem(this.storageKey)
    } catch {
      throw new PendingRecordStoreError('storage_unavailable')
    }
  }

  captureUnrecognizedSnapshot(): { reason: 'unsupported_schema' | 'invalid_record' | 'invalid_json'; raw: string } | null {
    const current = this.readWithRaw()
    if (current.read.kind !== 'unrecognized' || current.raw === null) return null
    return { reason: current.read.reason, raw: current.raw }
  }

  /** Clears only the exact unrecognized local bytes after an explicit user confirmation. */
  clearUnrecognized(
    expectedRaw: string,
    explicitlyAcknowledgeOnlyLocalMarkerWillBeDiscarded: boolean,
  ): void {
    if (explicitlyAcknowledgeOnlyLocalMarkerWillBeDiscarded !== true) {
      throw new PendingRecordStoreError('explicit_acknowledgement_required')
    }
    const current = this.readWithRaw()
    if (current.read.kind !== 'unrecognized' || current.raw !== expectedRaw) {
      throw new PendingRecordStoreError('stale_unrecognized_record')
    }
    try {
      this.storage.removeItem(this.storageKey)
    } catch {
      throw new PendingRecordStoreError('storage_unavailable')
    }
  }

  private write(value: PlanningRequestPendingRecord): void {
    try {
      this.storage.setItem(this.storageKey, JSON.stringify(value))
    } catch {
      throw new PendingRecordStoreError('storage_unavailable')
    }
  }

  private readWithRaw(): { read: PendingRecordRead; raw: string | null } {
    let raw: string | null
    try {
      raw = this.storage.getItem(this.storageKey)
    } catch {
      return { read: { kind: 'unavailable' }, raw: null }
    }
    if (raw === null) return { read: { kind: 'empty' }, raw }
    if (new TextEncoder().encode(raw).byteLength > MAX_PENDING_RECORD_BYTES) {
      return { read: { kind: 'unrecognized', reason: 'invalid_record' }, raw }
    }

    let parsed: unknown
    try {
      parsed = JSON.parse(raw)
    } catch {
      return { read: { kind: 'unrecognized', reason: 'invalid_json' }, raw }
    }
    if (isPlainObject(parsed) && parsed.schema_version !== 1) {
      return { read: { kind: 'unrecognized', reason: 'unsupported_schema' }, raw }
    }
    if (!isPendingRecord(parsed)) return { read: { kind: 'unrecognized', reason: 'invalid_record' }, raw }
    return { read: { kind: 'pending', value: parsed }, raw }
  }
}
