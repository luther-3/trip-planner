import { MobileApiError } from './http'
import type { MobileReadEndpoint } from './http'
import { withConnectedMobileRead } from './connection'
import { createSnapshotStore } from './snapshot-store'
import { assertSnapshotWire, normalizeSnapshotUuid } from './snapshot-validation'
import type { RemoteTripItem, RemoteTripList, StoredSnapshotRecord } from './snapshot-types'

const SNAPSHOT_PAGE_SIZE = 50
const SHA256_PATTERN = /^[0-9a-f]{64}$/
const DATE_PATTERN = /^\d{4}-\d{2}-\d{2}$/
const ISO_TIMESTAMP_PATTERN = /^\d{4}-\d{2}-\d{2}T.+(?:Z|[+-]\d{2}:\d{2})$/i

export async function listComputerTrips(offset = 0, limit = SNAPSHOT_PAGE_SIZE): Promise<RemoteTripList> {
  if (!Number.isInteger(offset) || offset < 0 || !Number.isInteger(limit) || limit < 1 || limit > 100) {
    throw new MobileApiError('行程列表分页参数无效', undefined, 'mobile_trip_list_invalid')
  }

  return withConnectedMobileRead('trip_list', async connection => {
    const raw = await connection.request<unknown>('/api/mobile/trips', {
      method: 'GET',
      params: { offset, limit }
    })
    const page = validateRemoteTripList(raw, connection.server_id, offset, limit)
    if (!connection.isSessionCurrent()) throw new MobileApiError('电脑连接已变化，列表读取已取消', undefined, 'mobile_operation_superseded')
    return page
  })
}

export async function downloadComputerTrip(item: RemoteTripItem): Promise<StoredSnapshotRecord> {
  const tripId = requireUuid(item.trip_id, 'trip_id')
  const versionId = requireUuid(item.trip_version_id, 'trip_version_id')
  const expected: RemoteTripItem = {
    ...item,
    trip_id: tripId,
    trip_version_id: versionId
  }

  return withConnectedMobileRead('snapshot_download', async connection => {
    const endpoint = `/api/mobile/trips/${encodeURIComponent(tripId)}/versions/${encodeURIComponent(versionId)}/snapshot` as MobileReadEndpoint
    const wire = await connection.request<unknown>(endpoint, { method: 'GET' })
    const validated = assertSnapshotWire(wire, {
      server_id: connection.server_id,
      trip_id: tripId,
      trip_version_id: versionId,
      version_no: expected.version_no,
      plan_hash: expected.plan_hash
    })
    const store = createSnapshotStore()
    const persisted = await store.save(validated.wire, {
      server_id: connection.server_id,
      expected,
      isSessionCurrent: connection.isSessionCurrent
    })
    // save() returns only after a durable readback; this post-check closes the race
    // between storage completion and the connection wrapper's final return.
    if (!connection.isSessionCurrent()) {
      throw new MobileApiError('电脑连接已变化；快照仅保留在原电脑身份下，未报告为已保存', undefined, 'mobile_operation_superseded')
    }
    if (persisted.wire.payload_sha256 !== validated.wire.payload_sha256) {
      throw new MobileApiError('持久化读回与下载快照不一致', undefined, 'mobile_snapshot_readback_invalid')
    }
    return persisted
  })
}

export function validateRemoteTripList(
  input: unknown,
  expectedServerId: string,
  expectedOffset: number,
  expectedLimit: number
): RemoteTripList {
  const value = object(input, '行程列表格式无效')
  exactKeys(value, ['server_id', 'items', 'total', 'offset', 'limit'], '行程列表包含不支持的字段')
  const serverId = requireUuid(value.server_id, 'server_id')
  if (serverId !== requireUuid(expectedServerId, 'server_id')) throw new MobileApiError('电脑身份已变化，行程列表未采用', undefined, 'mobile_server_mismatch')
  if (!Number.isInteger(value.total) || (value.total as number) < 0) invalidList('total')
  if (value.offset !== expectedOffset || value.limit !== expectedLimit) invalidList('分页信息')
  if (!Array.isArray(value.items)) invalidList('items')
  const items = value.items.map((item, index) => validateRemoteTripItem(item, index))
  const unique = new Set(items.map(item => `${item.trip_id}/${item.trip_version_id}`))
  if (unique.size !== items.length) invalidList('重复版本')
  return {
    server_id: serverId,
    items,
    total: value.total as number,
    offset: expectedOffset,
    limit: expectedLimit
  }
}

export function validateRemoteTripItem(input: unknown, index = 0): RemoteTripItem {
  const field = `行程 ${index + 1}`
  const value = object(input, `${field}格式无效`)
  exactKeys(value, ['trip_id', 'trip_version_id', 'version_no', 'plan_hash', 'city', 'start_date', 'end_date', 'updated_at'], `${field}包含不支持的字段`)
  const tripId = requireUuid(value.trip_id, `${field}.trip_id`)
  const versionId = requireUuid(value.trip_version_id, `${field}.trip_version_id`)
  if (!Number.isInteger(value.version_no) || (value.version_no as number) < 1) invalidList(`${field}.version_no`)
  if (typeof value.plan_hash !== 'string' || !SHA256_PATTERN.test(value.plan_hash)) invalidList(`${field}.plan_hash`)
  if (typeof value.city !== 'string') invalidList(`${field}.city`)
  if (typeof value.start_date !== 'string' || !DATE_PATTERN.test(value.start_date) || !validDate(value.start_date)) invalidList(`${field}.start_date`)
  if (typeof value.end_date !== 'string' || !DATE_PATTERN.test(value.end_date) || !validDate(value.end_date)) invalidList(`${field}.end_date`)
  if (typeof value.updated_at !== 'string' || !ISO_TIMESTAMP_PATTERN.test(value.updated_at) || !Number.isFinite(Date.parse(value.updated_at))) invalidList(`${field}.updated_at`)
  return {
    trip_id: tripId,
    trip_version_id: versionId,
    version_no: value.version_no as number,
    plan_hash: value.plan_hash,
    city: value.city,
    start_date: value.start_date,
    end_date: value.end_date,
    updated_at: value.updated_at
  }
}

function requireUuid(value: unknown, field: string): string {
  const normalized = normalizeSnapshotUuid(value)
  if (!normalized) invalidList(`${field}不是有效UUID`)
  return normalized
}

function object(value: unknown, message: string): Record<string, unknown> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) invalidList(message)
  return value as Record<string, unknown>
}

function exactKeys(value: Record<string, unknown>, allowed: string[], message: string): void {
  const accepted = new Set(allowed)
  if (Object.keys(value).some(key => !accepted.has(key))) invalidList(message)
}

function validDate(value: string): boolean {
  const date = new Date(`${value}T00:00:00Z`)
  return Number.isFinite(date.getTime()) && date.toISOString().slice(0, 10) === value
}

function invalidList(field: string): never {
  throw new MobileApiError(`电脑返回的${field}无效`, undefined, 'mobile_trip_list_invalid')
}
