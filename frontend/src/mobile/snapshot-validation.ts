import { sha256 } from '@noble/hashes/sha2.js'
import { bytesToHex, utf8ToBytes } from '@noble/hashes/utils.js'
import type {
  ChecklistState,
  SnapshotPayload,
  SnapshotReadinessEvidence,
  SnapshotReadinessItem,
  SnapshotReleaseRule,
  SnapshotTripPlan,
  SnapshotTicketEvidence,
  SnapshotTicketItem,
  SnapshotWire,
  StoredSnapshotRecord
} from './snapshot-types'

export const MAX_SNAPSHOT_PAYLOAD_BYTES = 2 * 1024 * 1024

const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const SHA256_PATTERN = /^[0-9a-f]{64}$/
const ISO_TIMESTAMP_PATTERN = /^\d{4}-\d{2}-\d{2}T/
const DATE_PATTERN = /^\d{4}-\d{2}-\d{2}$/
const CHECKLIST_STATES: ChecklistState[] = ['disabled', 'absent', 'pending', 'ready', 'partial', 'stale', 'failed']
const NO_ITEMS_STATES = new Set<ChecklistState>(['disabled', 'absent', 'pending', 'failed'])

export type SnapshotValidationCode =
  | 'invalid_wire'
  | 'unsupported_schema'
  | 'invalid_hash'
  | 'invalid_payload'
  | 'wrong_source'
  | 'snapshot_conflict'

export class SnapshotValidationError extends Error {
  constructor(readonly code: SnapshotValidationCode, message: string) {
    super(message)
    this.name = 'SnapshotValidationError'
  }
}

export interface ExpectedSnapshotIdentity {
  server_id?: string
  trip_id?: string
  trip_version_id?: string
  version_no?: number
  plan_hash?: string
}

export function normalizeSnapshotUuid(value: unknown): string | null {
  return typeof value === 'string' && UUID_PATTERN.test(value) ? value.toLowerCase() : null
}

export function isSnapshotUuid(value: unknown): value is string {
  return normalizeSnapshotUuid(value) !== null
}

export function snapshotPayloadSha256(payloadJson: string): string {
  return bytesToHex(sha256(utf8ToBytes(payloadJson)))
}

export function assertSnapshotWire(
  input: unknown,
  expected: ExpectedSnapshotIdentity = {}
): { wire: SnapshotWire; payload: SnapshotPayload } {
  const wireObject = record(input, 'Snapshot wire is invalid')
  exactKeys(wireObject, ['schema_version', 'payload_json', 'payload_sha256'], ['schema_version', 'payload_json', 'payload_sha256'])
  if (wireObject.schema_version !== 1) {
    throw new SnapshotValidationError('unsupported_schema', 'Snapshot wire schema is not supported')
  }
  if (typeof wireObject.payload_json !== 'string' || typeof wireObject.payload_sha256 !== 'string') {
    throw new SnapshotValidationError('invalid_wire', 'Snapshot wire fields are invalid')
  }

  if (wireObject.payload_json.length > MAX_SNAPSHOT_PAYLOAD_BYTES) {
    throw new SnapshotValidationError('invalid_wire', 'Snapshot exceeds the 2 MiB limit')
  }
  const payloadBytes = utf8ToBytes(wireObject.payload_json)
  if (payloadBytes.byteLength > MAX_SNAPSHOT_PAYLOAD_BYTES) {
    throw new SnapshotValidationError('invalid_wire', 'Snapshot exceeds the 2 MiB limit')
  }
  if (!SHA256_PATTERN.test(wireObject.payload_sha256)) {
    throw new SnapshotValidationError('invalid_hash', 'Snapshot digest is invalid')
  }
  if (bytesToHex(sha256(payloadBytes)) !== wireObject.payload_sha256) {
    throw new SnapshotValidationError('invalid_hash', 'Snapshot digest does not match its payload')
  }

  let parsed: unknown
  try {
    parsed = JSON.parse(wireObject.payload_json) as unknown
  } catch {
    throw new SnapshotValidationError('invalid_payload', 'Snapshot payload is not valid JSON')
  }
  rejectBlockedFields(parsed)
  const payload = validatePayload(parsed)
  matchExpectedIdentity(payload, expected)
  return {
    wire: {
      schema_version: 1,
      payload_json: wireObject.payload_json,
      payload_sha256: wireObject.payload_sha256
    },
    payload
  }
}

export function assertStoredSnapshotRecord(
  input: unknown,
  expected: ExpectedSnapshotIdentity = {}
): { record: StoredSnapshotRecord; payload: SnapshotPayload } {
  const value = record(input, 'Stored snapshot record is invalid')
  exactKeys(value, ['storage_schema_version', 'saved_at', 'wire'], ['storage_schema_version', 'saved_at', 'wire'])
  if (value.storage_schema_version !== 1) {
    throw new SnapshotValidationError('unsupported_schema', 'Stored snapshot schema is not supported')
  }
  const savedAt = timestamp(value.saved_at, 'saved_at')
  const validatedWire = assertSnapshotWire(value.wire, expected)
  return {
    record: {
      storage_schema_version: 1,
      saved_at: savedAt,
      wire: validatedWire.wire
    },
    payload: validatedWire.payload
  }
}

function validatePayload(value: unknown): SnapshotPayload {
  const payload = record(value, 'Snapshot payload is invalid')
  exactKeys(
    payload,
    ['schema_version', 'server_id', 'trip_id', 'trip_version_id', 'version_no', 'plan_hash', 'trip_created_at', 'exported_at', 'plan', 'hotel_selection', 'readiness', 'tickets'],
    ['schema_version', 'server_id', 'trip_id', 'trip_version_id', 'version_no', 'plan_hash', 'trip_created_at', 'exported_at', 'plan', 'hotel_selection', 'readiness', 'tickets']
  )
  if (payload.schema_version !== 1) {
    throw new SnapshotValidationError('unsupported_schema', 'Snapshot payload schema is not supported')
  }
  const serverId = uuid(payload.server_id, 'server_id')
  const tripId = uuid(payload.trip_id, 'trip_id')
  const versionId = uuid(payload.trip_version_id, 'trip_version_id')
  const versionNo = integer(payload.version_no, 'version_no', 1)
  const planHash = digest(payload.plan_hash, 'plan_hash')
  const tripCreatedAt = timestamp(payload.trip_created_at, 'trip_created_at')
  const exportedAt = timestamp(payload.exported_at, 'exported_at')
  const plan = validatePlan(payload.plan)
  const hotelSelection = validateHotelSelection(payload.hotel_selection)
  const readiness = validateReadinessSection(payload.readiness, versionId, planHash)
  const tickets = validateTicketSection(payload.tickets, versionId, planHash)

  return {
    schema_version: 1,
    server_id: serverId,
    trip_id: tripId,
    trip_version_id: versionId,
    version_no: versionNo,
    plan_hash: planHash,
    trip_created_at: tripCreatedAt,
    exported_at: exportedAt,
    plan,
    hotel_selection: hotelSelection,
    readiness,
    tickets
  }
}

function validatePlan(input: unknown): SnapshotTripPlan {
  const plan = record(input, 'Trip plan is invalid')
  exactKeys(plan, ['city', 'start_date', 'end_date', 'days', 'weather_info', 'overall_suggestions', 'budget'], ['city', 'start_date', 'end_date', 'days', 'weather_info', 'overall_suggestions'])
  const days = array(plan.days, 'plan.days').map((item, index) => validateDay(item, `plan.days[${index}]`))
  const weather = array(plan.weather_info, 'plan.weather_info').map((item, index) => validateWeather(item, `plan.weather_info[${index}]`))
  let budget: SnapshotPayload['plan']['budget']
  if (plan.budget !== undefined && plan.budget !== null) {
    const budgetObject = record(plan.budget, 'plan.budget is invalid')
    exactKeys(budgetObject, ['total_attractions', 'total_hotels', 'total_meals', 'total_transportation', 'total'], ['total_attractions', 'total_hotels', 'total_meals', 'total_transportation', 'total'])
    for (const key of ['total_attractions', 'total_hotels', 'total_meals', 'total_transportation', 'total']) numberFinite(budgetObject[key], `plan.budget.${key}`)
    budget = budgetObject as unknown as NonNullable<SnapshotPayload['plan']['budget']>
  } else if (plan.budget === null) {
    budget = undefined
  }
  return {
    city: string(plan.city, 'plan.city'),
    start_date: dateString(plan.start_date, 'plan.start_date'),
    end_date: dateString(plan.end_date, 'plan.end_date'),
    days,
    weather_info: weather,
    overall_suggestions: string(plan.overall_suggestions, 'plan.overall_suggestions'),
    ...(budget && { budget })
  }
}

function validateDay(input: unknown, field: string): SnapshotTripPlan['days'][number] {
  const day = record(input, `${field} is invalid`)
  exactKeys(day, ['date', 'day_index', 'description', 'transportation', 'accommodation', 'hotel', 'attractions', 'meals'], ['date', 'day_index', 'description', 'transportation', 'accommodation', 'attractions', 'meals'])
  const attractions = array(day.attractions, `${field}.attractions`).map((item, index) => validateAttraction(item, `${field}.attractions[${index}]`))
  const meals = array(day.meals, `${field}.meals`).map((item, index) => validateMeal(item, `${field}.meals[${index}]`))
  const hotel = day.hotel === undefined || day.hotel === null ? undefined : validateHotel(day.hotel, `${field}.hotel`)
  return {
    date: dateString(day.date, `${field}.date`),
    day_index: integer(day.day_index, `${field}.day_index`, 0),
    description: string(day.description, `${field}.description`),
    transportation: string(day.transportation, `${field}.transportation`),
    accommodation: string(day.accommodation, `${field}.accommodation`),
    ...(hotel && { hotel }),
    attractions,
    meals
  }
}

function validateAttraction(input: unknown, field: string): SnapshotTripPlan['days'][number]['attractions'][number] {
  const item = record(input, `${field} is invalid`)
  exactKeys(item, ['name', 'address', 'location', 'visit_duration', 'description', 'category', 'rating', 'photos', 'poi_id', 'image_url', 'ticket_price'], ['name', 'address', 'location', 'visit_duration', 'description'])
  const location = validateLocation(item.location, `${field}.location`)
  const photos = item.photos === undefined || item.photos === null
    ? item.photos as null | undefined
    : array(item.photos, `${field}.photos`).map((photo, index) => string(photo, `${field}.photos[${index}]`))
  const rating = item.rating === undefined || item.rating === null ? item.rating as null | undefined : numberFinite(item.rating, `${field}.rating`)
  const ticketPrice = item.ticket_price === undefined || item.ticket_price === null ? item.ticket_price as null | undefined : numberFinite(item.ticket_price, `${field}.ticket_price`)
  return {
    name: string(item.name, `${field}.name`),
    address: string(item.address, `${field}.address`),
    location,
    visit_duration: numberFinite(item.visit_duration, `${field}.visit_duration`),
    description: string(item.description, `${field}.description`),
    ...(item.category !== undefined && { category: nullableString(item.category, `${field}.category`) }),
    ...(rating !== undefined && { rating }),
    ...(photos !== undefined && { photos }),
    ...(item.poi_id !== undefined && { poi_id: nullableString(item.poi_id, `${field}.poi_id`) }),
    ...(item.image_url !== undefined && { image_url: nullableString(item.image_url, `${field}.image_url`) || undefined }),
    ...(ticketPrice !== undefined && { ticket_price: ticketPrice ?? undefined })
  }
}

function validateMeal(input: unknown, field: string): SnapshotTripPlan['days'][number]['meals'][number] {
  const item = record(input, `${field} is invalid`)
  exactKeys(item, ['type', 'name', 'address', 'location', 'description', 'estimated_cost'], ['type', 'name'])
  const location = item.location === undefined || item.location === null ? undefined : validateLocation(item.location, `${field}.location`)
  const estimatedCost = item.estimated_cost === undefined || item.estimated_cost === null ? undefined : numberFinite(item.estimated_cost, `${field}.estimated_cost`)
  return {
    type: string(item.type, `${field}.type`) as SnapshotPayload['plan']['days'][number]['meals'][number]['type'],
    name: string(item.name, `${field}.name`),
    ...(item.address !== undefined && { address: nullableString(item.address, `${field}.address`) }),
    ...(location && { location }),
    ...(item.description !== undefined && { description: nullableString(item.description, `${field}.description`) }),
    ...(estimatedCost !== undefined && { estimated_cost: estimatedCost })
  }
}

function validateHotel(input: unknown, field: string): NonNullable<SnapshotTripPlan['days'][number]['hotel']> {
  const item = record(input, `${field} is invalid`)
  exactKeys(item, ['name', 'address', 'location', 'price_range', 'rating', 'distance', 'type', 'estimated_cost'], ['name', 'address', 'price_range', 'rating', 'distance', 'type'])
  const location = item.location === undefined || item.location === null ? undefined : validateLocation(item.location, `${field}.location`)
  const cost = item.estimated_cost === undefined || item.estimated_cost === null ? undefined : numberFinite(item.estimated_cost, `${field}.estimated_cost`)
  return {
    name: string(item.name, `${field}.name`),
    address: string(item.address, `${field}.address`),
    ...(location && { location }),
    price_range: string(item.price_range, `${field}.price_range`),
    rating: (typeof item.rating === 'string') ? item.rating : item.rating === null ? null : numberFinite(item.rating, `${field}.rating`),
    distance: string(item.distance, `${field}.distance`),
    type: string(item.type, `${field}.type`),
    ...(cost !== undefined && { estimated_cost: cost })
  }
}

function validateWeather(input: unknown, field: string): SnapshotPayload['plan']['weather_info'][number] {
  const item = record(input, `${field} is invalid`)
  exactKeys(item, ['date', 'day_weather', 'night_weather', 'day_temp', 'night_temp', 'wind_direction', 'wind_power'], ['date', 'day_weather', 'night_weather', 'day_temp', 'night_temp', 'wind_direction', 'wind_power'])
  return {
    date: dateString(item.date, `${field}.date`),
    day_weather: string(item.day_weather, `${field}.day_weather`),
    night_weather: string(item.night_weather, `${field}.night_weather`),
    day_temp: (typeof item.day_temp === 'string') ? item.day_temp : numberFinite(item.day_temp, `${field}.day_temp`),
    night_temp: (typeof item.night_temp === 'string') ? item.night_temp : numberFinite(item.night_temp, `${field}.night_temp`),
    wind_direction: string(item.wind_direction, `${field}.wind_direction`),
    wind_power: string(item.wind_power, `${field}.wind_power`)
  }
}

function validateLocation(input: unknown, field: string): { longitude: number; latitude: number } {
  const item = record(input, `${field} is invalid`)
  exactKeys(item, ['longitude', 'latitude'], ['longitude', 'latitude'])
  return {
    longitude: numberFinite(item.longitude, `${field}.longitude`),
    latitude: numberFinite(item.latitude, `${field}.latitude`)
  }
}

function validateHotelSelection(input: unknown): SnapshotPayload['hotel_selection'] {
  if (input === null) return null
  const item = record(input, 'hotel_selection is invalid')
  exactKeys(item, ['status', 'name', 'property_id', 'source_version_id'], ['status', 'name', 'property_id', 'source_version_id'])
  if (item.status !== 'user_selected') invalid('hotel_selection.status is invalid')
  return {
    status: 'user_selected',
    name: string(item.name, 'hotel_selection.name'),
    property_id: string(item.property_id, 'hotel_selection.property_id'),
    source_version_id: uuid(item.source_version_id, 'hotel_selection.source_version_id')
  }
}

function validateReadinessSection(input: unknown, versionId: string, planHash: string): SnapshotPayload['readiness'] {
  const section = validateSection(input, 'readiness', versionId, planHash)
  const items = array(section.items, 'readiness.items').map((item, index) => validateReadinessItem(item, `readiness.items[${index}]`))
  enforceSectionState(section.state, items.length, 'readiness')
  return { ...section, items }
}

function validateTicketSection(input: unknown, versionId: string, planHash: string): SnapshotPayload['tickets'] {
  const section = validateSection(input, 'tickets', versionId, planHash)
  const items = array(section.items, 'tickets.items').map((item, index) => validateTicketItem(item, `tickets.items[${index}]`))
  enforceSectionState(section.state, items.length, 'tickets')
  return { ...section, items }
}

function validateSection(input: unknown, field: string, versionId: string, planHash: string): SnapshotPayload['readiness'] {
  const section = record(input, `${field} is invalid`)
  exactKeys(section, ['state', 'run_id', 'trip_version_id', 'plan_hash', 'captured_at', 'items'], ['state', 'run_id', 'trip_version_id', 'plan_hash', 'captured_at', 'items'])
  if (!CHECKLIST_STATES.includes(section.state as ChecklistState)) invalid(`${field}.state is invalid`)
  const sectionVersion = nullableUuid(section.trip_version_id, `${field}.trip_version_id`)
  const sectionHash = section.plan_hash === null ? null : digest(section.plan_hash, `${field}.plan_hash`)
  if (sectionVersion !== null && sectionVersion !== versionId) invalid(`${field} belongs to another trip version`)
  if (sectionHash !== null && sectionHash !== planHash) invalid(`${field} belongs to another plan hash`)
  const items = array(section.items, `${field}.items`)
  if (items.length > 0 && (
    typeof section.run_id !== 'string' || !section.run_id ||
    sectionVersion === null || sectionHash === null
  )) invalid(`${field} items require a matching run and version identity`)
  return {
    state: section.state as ChecklistState,
    run_id: nullableString(section.run_id, `${field}.run_id`),
    trip_version_id: sectionVersion,
    plan_hash: sectionHash,
    captured_at: section.captured_at === null ? null : timestamp(section.captured_at, `${field}.captured_at`),
    items: items as SnapshotReadinessItem[]
  }
}

function validateReadinessItem(input: unknown, field: string): SnapshotReadinessItem {
  const item = record(input, `${field} is invalid`)
  exactKeys(item, ['id', 'title', 'description', 'target_label', 'domain', 'action_type', 'severity', 'progress', 'official_open_at', 'official_deadline', 'suggested_check_at', 'deadline_kind', 'trusted_url', 'materials', 'user_note', 'user_due_at', 'evidence'], ['id', 'title', 'description', 'target_label', 'domain', 'action_type', 'severity', 'progress', 'official_open_at', 'official_deadline', 'suggested_check_at', 'deadline_kind', 'trusted_url', 'materials', 'user_note', 'user_due_at', 'evidence'])
  const domains = ['audit', 'restaurant', 'ticket', 'manual'] as const
  const actionTypes = ['reservation', 'ticket_purchase', 'identity_prepare', 'requirement_check', 'document_prepare', 'other'] as const
  const severities = ['blocking', 'important', 'info'] as const
  const progress = ['pending', 'completed', 'dismissed', 'stale'] as const
  const deadlineKinds = ['none', 'official', 'suggested'] as const
  const evidence = array(item.evidence, `${field}.evidence`).map((value, index) => validateReadinessEvidence(value, `${field}.evidence[${index}]`))
  return {
    id: string(item.id, `${field}.id`),
    title: string(item.title, `${field}.title`),
    description: string(item.description, `${field}.description`),
    target_label: string(item.target_label, `${field}.target_label`),
    domain: enumValue(item.domain, domains, `${field}.domain`),
    action_type: enumValue(item.action_type, actionTypes, `${field}.action_type`),
    severity: enumValue(item.severity, severities, `${field}.severity`),
    progress: enumValue(item.progress, progress, `${field}.progress`),
    official_open_at: nullableTimestamp(item.official_open_at, `${field}.official_open_at`),
    official_deadline: nullableTimestamp(item.official_deadline, `${field}.official_deadline`),
    suggested_check_at: nullableTimestamp(item.suggested_check_at, `${field}.suggested_check_at`),
    deadline_kind: enumValue(item.deadline_kind, deadlineKinds, `${field}.deadline_kind`),
    trusted_url: nullableString(item.trusted_url, `${field}.trusted_url`),
    materials: stringArray(item.materials, `${field}.materials`),
    user_note: nullableString(item.user_note, `${field}.user_note`),
    user_due_at: nullableTimestamp(item.user_due_at, `${field}.user_due_at`),
    evidence
  }
}

function validateReadinessEvidence(input: unknown, field: string): SnapshotReadinessEvidence {
  const item = record(input, `${field} is invalid`)
  exactKeys(item, ['title', 'excerpt', 'authority', 'captured_at', 'valid_until'], ['title', 'excerpt', 'authority', 'captured_at', 'valid_until'])
  return {
    title: nullableString(item.title, `${field}.title`),
    excerpt: nullableString(item.excerpt, `${field}.excerpt`),
    authority: string(item.authority, `${field}.authority`),
    captured_at: timestamp(item.captured_at, `${field}.captured_at`),
    valid_until: nullableTimestamp(item.valid_until, `${field}.valid_until`)
  }
}

function validateTicketItem(input: unknown, field: string): SnapshotTicketItem {
  const item = record(input, `${field} is invalid`)
  exactKeys(item, ['id', 'target_label', 'visit_date', 'requirement', 'real_name_status', 'release_rule', 'official_open_at', 'official_deadline', 'suggested_check_at', 'official_url', 'materials', 'ticket_price_text', 'rule_text', 'status', 'checked_at', 'valid_until', 'evidence'], ['id', 'target_label', 'visit_date', 'requirement', 'real_name_status', 'release_rule', 'official_open_at', 'official_deadline', 'suggested_check_at', 'official_url', 'materials', 'ticket_price_text', 'rule_text', 'status', 'checked_at', 'valid_until', 'evidence'])
  const requirements = ['not_required', 'free_reservation', 'timed_reservation', 'paid_ticket', 'on_site', 'unknown', 'conflict'] as const
  const realNameStatuses = ['required', 'not_required', 'unknown', 'conflict'] as const
  const statuses = ['confirmed', 'unknown', 'conflict', 'unavailable'] as const
  const evidence = array(item.evidence, `${field}.evidence`).map((value, index) => validateTicketEvidence(value, `${field}.evidence[${index}]`))
  return {
    id: string(item.id, `${field}.id`),
    target_label: string(item.target_label, `${field}.target_label`),
    visit_date: dateString(item.visit_date, `${field}.visit_date`),
    requirement: enumValue(item.requirement, requirements, `${field}.requirement`),
    real_name_status: enumValue(item.real_name_status, realNameStatuses, `${field}.real_name_status`),
    release_rule: validateReleaseRule(item.release_rule, `${field}.release_rule`),
    official_open_at: nullableTimestamp(item.official_open_at, `${field}.official_open_at`),
    official_deadline: nullableTimestamp(item.official_deadline, `${field}.official_deadline`),
    suggested_check_at: nullableTimestamp(item.suggested_check_at, `${field}.suggested_check_at`),
    official_url: nullableString(item.official_url, `${field}.official_url`),
    materials: stringArray(item.materials, `${field}.materials`),
    ticket_price_text: nullableString(item.ticket_price_text, `${field}.ticket_price_text`),
    rule_text: nullableString(item.rule_text, `${field}.rule_text`),
    status: enumValue(item.status, statuses, `${field}.status`),
    checked_at: timestamp(item.checked_at, `${field}.checked_at`),
    valid_until: nullableTimestamp(item.valid_until, `${field}.valid_until`),
    evidence
  }
}

function validateReleaseRule(input: unknown, field: string): SnapshotReleaseRule {
  const item = record(input, `${field} is invalid`)
  exactKeys(item, ['kind', 'fixed_datetime', 'advance_days', 'daily_time', 'timezone'], ['kind', 'fixed_datetime', 'advance_days', 'daily_time', 'timezone'])
  const kinds = ['none', 'fixed_datetime', 'rolling_advance_days', 'daily_time_unknown_date', 'unknown'] as const
  const kind = enumValue(item.kind, kinds, `${field}.kind`)
  const advanceDays = item.advance_days === null ? null : integer(item.advance_days, `${field}.advance_days`, 0)
  const dailyTime = nullableString(item.daily_time, `${field}.daily_time`)
  if (dailyTime !== null && !/^(?:[01]\d|2[0-3]):[0-5]\d$/.test(dailyTime)) invalid(`${field}.daily_time is invalid`)
  if (item.timezone !== 'Asia/Shanghai') invalid(`${field}.timezone is unsupported`)
  return {
    kind,
    fixed_datetime: nullableTimestamp(item.fixed_datetime, `${field}.fixed_datetime`),
    advance_days: advanceDays,
    daily_time: dailyTime,
    timezone: 'Asia/Shanghai'
  }
}

function validateTicketEvidence(input: unknown, field: string): SnapshotTicketEvidence {
  const item = record(input, `${field} is invalid`)
  exactKeys(item, ['title', 'excerpt', 'authority', 'source_url', 'captured_at', 'valid_until', 'is_stale'], ['title', 'excerpt', 'authority', 'source_url', 'captured_at', 'valid_until', 'is_stale'])
  if (typeof item.is_stale !== 'boolean') invalid(`${field}.is_stale is invalid`)
  return {
    title: nullableString(item.title, `${field}.title`),
    excerpt: nullableString(item.excerpt, `${field}.excerpt`),
    authority: string(item.authority, `${field}.authority`),
    source_url: nullableString(item.source_url, `${field}.source_url`),
    captured_at: timestamp(item.captured_at, `${field}.captured_at`),
    valid_until: nullableTimestamp(item.valid_until, `${field}.valid_until`),
    is_stale: item.is_stale
  }
}

function enforceSectionState(state: ChecklistState, count: number, field: string): void {
  if (NO_ITEMS_STATES.has(state) && count !== 0) invalid(`${field} state cannot contain items`)
}

function matchExpectedIdentity(payload: SnapshotPayload, expected: ExpectedSnapshotIdentity): void {
  const comparisons: Array<[keyof ExpectedSnapshotIdentity, string | number]> = [
    ['server_id', payload.server_id],
    ['trip_id', payload.trip_id],
    ['trip_version_id', payload.trip_version_id],
    ['version_no', payload.version_no],
    ['plan_hash', payload.plan_hash]
  ]
  for (const [key, actual] of comparisons) {
    const wanted = expected[key]
    if (wanted === undefined) continue
    const normalizedWanted = typeof wanted === 'string' && ['server_id', 'trip_id', 'trip_version_id'].includes(key)
      ? normalizeSnapshotUuid(wanted)
      : wanted
    if (normalizedWanted !== actual) {
      throw new SnapshotValidationError('wrong_source', `Snapshot ${key} does not match the requested trip`)
    }
  }
}

function rejectBlockedFields(input: unknown, depth = 0): void {
  if (depth > 40) invalid('Snapshot nesting is too deep')
  if (typeof input === 'number' && !Number.isFinite(input)) invalid('Snapshot contains a non-finite number')
  if (Array.isArray(input)) {
    for (const item of input) rejectBlockedFields(item, depth + 1)
    return
  }
  if (!input || typeof input !== 'object') return
  for (const [key, value] of Object.entries(input)) {
    if (/^(?:password|access_token|refresh_token|token|api_key|model_key|prompt|provider_response|provider_data|source_ref|raw_request|raw_response|database_path)$/i.test(key)) {
      invalid('Snapshot contains a forbidden field')
    }
    rejectBlockedFields(value, depth + 1)
  }
}

function record(value: unknown, message: string): Record<string, unknown> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) invalid(message)
  return value as Record<string, unknown>
}

function exactKeys(value: Record<string, unknown>, allowed: string[], required: string[]): void {
  const allowedSet = new Set(allowed)
  for (const key of Object.keys(value)) if (!allowedSet.has(key)) invalid(`Snapshot contains an unsupported field: ${key}`)
  for (const key of required) if (!(key in value)) invalid(`Snapshot is missing a required field: ${key}`)
}

function array(value: unknown, field: string): unknown[] {
  if (!Array.isArray(value)) invalid(`${field} is invalid`)
  return value
}

function string(value: unknown, field: string): string {
  if (typeof value !== 'string') invalid(`${field} is invalid`)
  return value
}

function nullableString(value: unknown, field: string): string | null {
  if (value === null) return null
  return string(value, field)
}

function stringArray(value: unknown, field: string): string[] {
  return array(value, field).map((item, index) => string(item, `${field}[${index}]`))
}

function integer(value: unknown, field: string, minimum: number): number {
  if (typeof value !== 'number' || !Number.isInteger(value) || value < minimum) invalid(`${field} is invalid`)
  return value
}

function numberFinite(value: unknown, field: string): number {
  if (typeof value !== 'number' || !Number.isFinite(value)) invalid(`${field} is invalid`)
  return value
}

function enumValue<T extends string>(value: unknown, choices: readonly T[], field: string): T {
  if (typeof value !== 'string' || !choices.includes(value as T)) invalid(`${field} is invalid`)
  return value as T
}

function uuid(value: unknown, field: string): string {
  const normalized = normalizeSnapshotUuid(value)
  if (!normalized) invalid(`${field} is not a UUID`)
  return normalized
}

function nullableUuid(value: unknown, field: string): string | null {
  if (value === null) return null
  return uuid(value, field)
}

function digest(value: unknown, field: string): string {
  if (typeof value !== 'string' || !SHA256_PATTERN.test(value)) invalid(`${field} is not a SHA-256 digest`)
  return value
}

function timestamp(value: unknown, field: string): string {
  if (typeof value !== 'string' || !ISO_TIMESTAMP_PATTERN.test(value) || !/(?:Z|[+-]\d{2}:\d{2})$/i.test(value) || !Number.isFinite(Date.parse(value))) invalid(`${field} is not a valid timestamp`)
  return value
}

function nullableTimestamp(value: unknown, field: string): string | null {
  if (value === null) return null
  return timestamp(value, field)
}

function dateString(value: unknown, field: string): string {
  if (typeof value !== 'string' || !DATE_PATTERN.test(value) || !Number.isFinite(Date.parse(`${value}T00:00:00Z`)) || new Date(`${value}T00:00:00Z`).toISOString().slice(0, 10) !== value) invalid(`${field} is not a valid date`)
  return value
}

function invalid(message: string): never {
  throw new SnapshotValidationError('invalid_payload', message)
}
