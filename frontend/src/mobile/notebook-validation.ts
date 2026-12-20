import { sha256 } from '@noble/hashes/sha2.js'
import { bytesToHex, utf8ToBytes } from '@noble/hashes/utils.js'
import type {
  Notebook,
  NotebookEntry,
  NotebookWire,
  Receipt,
  StoredNotebookRecord,
  StoredReceiptRecord
} from './notebook-types'

export const MAX_NOTEBOOK_PAYLOAD_BYTES = 1024 * 1024
export const MAX_NOTEBOOK_ENTRIES = 500
export const MAX_NOTEBOOK_TEXT_CHARACTERS = 4000
export const MAX_NOTEBOOK_LABEL_CHARACTERS = 300
export const MAX_NOTEBOOK_TARGET_ID_CHARACTERS = 128
export const MAX_NOTEBOOK_LOCAL_RECORD_BYTES = 2 * 1024 * 1024

const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i
const SHA256_PATTERN = /^[0-9a-f]{64}$/
const ISO_TIMESTAMP_PATTERN = /^\d{4}-\d{2}-\d{2}T.+(?:Z|[+-]\d{2}:\d{2})$/i
const BLOCKED_FIELDS = new Set(['password', 'access_token', 'refresh_token', 'token', 'api_key', 'secret', 'authorization', 'cookie', 'session_token'])

export type NotebookValidationCode =
  | 'invalid_wire'
  | 'unsupported_schema'
  | 'invalid_hash'
  | 'invalid_notebook'
  | 'invalid_receipt'
  | 'wrong_source'

export class NotebookValidationError extends Error {
  constructor(readonly code: NotebookValidationCode, message: string) {
    super(message)
    this.name = 'NotebookValidationError'
  }
}

export interface ExpectedNotebookIdentity {
  server_id?: string
  trip_id?: string
  notebook_id?: string
  revision?: number
  payload_sha256?: string
}

export function normalizeNotebookUuid(value: unknown): string | null {
  return typeof value === 'string' && UUID_PATTERN.test(value) ? value.toLowerCase() : null
}

export function notebookPayloadSha256(payloadJson: string): string {
  return bytesToHex(sha256(utf8ToBytes(payloadJson)))
}

export function assertNotebookWire(
  input: unknown,
  expected: ExpectedNotebookIdentity = {}
): { wire: NotebookWire; notebook: Notebook } {
  const wireObject = object(input, '个人记录传输包格式无效', 'invalid_wire')
  exactKeys(wireObject, ['schema_version', 'payload_json', 'payload_sha256'], '个人记录传输包字段无效', 'invalid_wire')
  if (wireObject.schema_version !== 1) throw validationError('unsupported_schema', '个人记录版本暂不支持')
  if (typeof wireObject.payload_json !== 'string' || typeof wireObject.payload_sha256 !== 'string') {
    throw validationError('invalid_wire', '个人记录传输包字段无效')
  }

  const payloadBytes = utf8ToBytes(wireObject.payload_json)
  if (payloadBytes.byteLength > MAX_NOTEBOOK_PAYLOAD_BYTES) throw validationError('invalid_wire', '个人记录超过1 MiB上限')
  if (!SHA256_PATTERN.test(wireObject.payload_sha256)) throw validationError('invalid_hash', '个人记录摘要格式无效')
  if (bytesToHex(sha256(payloadBytes)) !== wireObject.payload_sha256) throw validationError('invalid_hash', '个人记录摘要不匹配')

  let parsed: unknown
  try { parsed = JSON.parse(wireObject.payload_json) as unknown }
  catch { throw validationError('invalid_notebook', '个人记录不是有效JSON') }
  rejectBlockedFields(parsed)
  const notebook = validateNotebook(parsed)
  matchExpectedIdentity(notebook, expected, wireObject.payload_sha256)
  return {
    wire: {
      schema_version: 1,
      payload_json: wireObject.payload_json,
      payload_sha256: wireObject.payload_sha256.toLowerCase()
    },
    notebook
  }
}

export function assertStoredNotebookRecord(
  input: unknown,
  expected: ExpectedNotebookIdentity = {}
): { record: StoredNotebookRecord; notebook: Notebook } {
  const value = object(input, '本机个人记录格式无效', 'invalid_notebook')
  exactKeys(value, ['storage_schema_version', 'saved_at', 'wire'], '本机个人记录字段无效', 'invalid_notebook')
  if (value.storage_schema_version !== 1) throw validationError('unsupported_schema', '本机个人记录版本暂不支持')
  const savedAt = timestamp(value.saved_at, '本机保存时间', 'invalid_notebook')
  const validated = assertNotebookWire(value.wire, expected)
  return {
    record: { storage_schema_version: 1, saved_at: savedAt, wire: validated.wire },
    notebook: validated.notebook
  }
}

export function assertReceipt(input: unknown, expected: ExpectedNotebookIdentity = {}): Receipt {
  const value = object(input, '电脑备份回执格式无效', 'invalid_receipt')
  exactKeys(value, ['schema_version', 'receipt_id', 'server_id', 'trip_id', 'notebook_id', 'revision', 'payload_sha256', 'received_at', 'status'], '电脑备份回执字段无效', 'invalid_receipt')
  if (value.schema_version !== 1) throw validationError('unsupported_schema', '电脑备份回执版本暂不支持')
  const receipt: Receipt = {
    schema_version: 1,
    receipt_id: uuid(value.receipt_id, '回执ID', 'invalid_receipt'),
    server_id: uuid(value.server_id, '电脑身份', 'invalid_receipt'),
    trip_id: uuid(value.trip_id, '行程ID', 'invalid_receipt'),
    notebook_id: uuid(value.notebook_id, '笔记本ID', 'invalid_receipt'),
    revision: positiveInteger(value.revision, '回执修订号', 'invalid_receipt'),
    payload_sha256: digest(value.payload_sha256, '回执摘要', 'invalid_receipt'),
    received_at: timestamp(value.received_at, '回执时间', 'invalid_receipt'),
    status: enumValue(value.status, ['stored'] as const, '回执状态', 'invalid_receipt')
  }
  matchReceiptIdentity(receipt, expected)
  return receipt
}

export function assertStoredReceiptRecord(
  input: unknown,
  expected: ExpectedNotebookIdentity = {}
): StoredReceiptRecord {
  const value = object(input, '本机回执格式无效', 'invalid_receipt')
  exactKeys(value, ['storage_schema_version', 'receipt'], '本机回执字段无效', 'invalid_receipt')
  if (value.storage_schema_version !== 1) throw validationError('unsupported_schema', '本机回执版本暂不支持')
  return { storage_schema_version: 1, receipt: assertReceipt(value.receipt, expected) }
}

function validateNotebook(input: unknown): Notebook {
  const value = object(input, '个人记录格式无效', 'invalid_notebook')
  exactKeys(value, ['schema_version', 'notebook_id', 'server_id', 'trip_id', 'revision', 'updated_at', 'entries'], '个人记录包含不支持的字段', 'invalid_notebook')
  if (value.schema_version !== 1) throw validationError('unsupported_schema', '个人记录版本暂不支持')
  if (!Array.isArray(value.entries) || value.entries.length > MAX_NOTEBOOK_ENTRIES) throw validationError('invalid_notebook', '个人记录条目数超过上限或格式无效')

  const notebook: Notebook = {
    schema_version: 1,
    notebook_id: uuid(value.notebook_id, '笔记本ID', 'invalid_notebook'),
    server_id: uuid(value.server_id, '电脑身份', 'invalid_notebook'),
    trip_id: uuid(value.trip_id, '行程ID', 'invalid_notebook'),
    revision: positiveInteger(value.revision, '笔记本修订号', 'invalid_notebook'),
    updated_at: timestamp(value.updated_at, '笔记本更新时间', 'invalid_notebook'),
    entries: value.entries.map((entry, index) => validateEntry(entry, index))
  }
  if (new Set(notebook.entries.map(entry => entry.id)).size !== notebook.entries.length) {
    throw validationError('invalid_notebook', '个人记录条目ID重复')
  }

  const readinessAnchors = new Set<string>()
  const notebookUpdated = Date.parse(notebook.updated_at)
  for (const entry of notebook.entries) {
    if (entry.revision > notebook.revision || Date.parse(entry.created_at) > Date.parse(entry.updated_at) || Date.parse(entry.updated_at) > notebookUpdated) {
      throw validationError('invalid_notebook', '个人记录修订或时间顺序无效')
    }
    if (entry.anchor.kind === 'trip' && entry.anchor.target_id !== notebook.trip_id) {
      throw validationError('invalid_notebook', '行程级记录目标与来源行程不匹配')
    }
    if (entry.anchor.kind === 'readiness') {
      if (entry.kind !== 'todo') throw validationError('invalid_notebook', '准备事项锚点只能用于待办')
      if (!entry.deleted) {
        const key = `${entry.source_trip_version_id}/${entry.source_plan_hash}/${entry.anchor.target_id}`
        if (readinessAnchors.has(key)) throw validationError('invalid_notebook', '同一准备事项存在重复待办')
        readinessAnchors.add(key)
      }
    }
  }
  return notebook
}

function validateEntry(input: unknown, index: number): NotebookEntry {
  const value = object(input, `个人记录第${index + 1}项格式无效`, 'invalid_notebook')
  exactKeys(value, ['id', 'kind', 'text', 'completed', 'deleted', 'revision', 'created_at', 'updated_at', 'source_trip_version_id', 'source_plan_hash', 'anchor'], '个人记录条目包含不支持的字段', 'invalid_notebook')
  const kind = enumValue(value.kind, ['note', 'todo'] as const, '条目类型', 'invalid_notebook')
  const text = string(value.text, '记录文字', 'invalid_notebook')
  if ([...text].length > MAX_NOTEBOOK_TEXT_CHARACTERS) throw validationError('invalid_notebook', '单条个人记录超过4000字符')
  if (typeof value.completed !== 'boolean' || typeof value.deleted !== 'boolean') throw validationError('invalid_notebook', '个人记录状态无效')
  if (kind === 'note' && value.completed !== false) throw validationError('invalid_notebook', '备注不能带待办完成状态')

  const anchorValue = object(value.anchor, '个人记录锚点无效', 'invalid_notebook')
  exactKeys(anchorValue, ['kind', 'target_id', 'label'], '个人记录锚点包含不支持的字段', 'invalid_notebook')
  const anchorKind = enumValue(anchorValue.kind, ['trip', 'readiness'] as const, '锚点类型', 'invalid_notebook')
  const targetId = string(anchorValue.target_id, '锚点目标', 'invalid_notebook')
  const label = string(anchorValue.label, '锚点名称', 'invalid_notebook')
  if (!targetId || [...targetId].length > MAX_NOTEBOOK_TARGET_ID_CHARACTERS) throw validationError('invalid_notebook', '锚点目标长度无效')
  if ([...label].length > MAX_NOTEBOOK_LABEL_CHARACTERS) throw validationError('invalid_notebook', '锚点名称超过300字符')

  return {
    id: uuid(value.id, '条目ID', 'invalid_notebook'),
    kind,
    text,
    completed: value.completed,
    deleted: value.deleted,
    revision: positiveInteger(value.revision, '条目修订号', 'invalid_notebook'),
    created_at: timestamp(value.created_at, '条目创建时间', 'invalid_notebook'),
    updated_at: timestamp(value.updated_at, '条目更新时间', 'invalid_notebook'),
    source_trip_version_id: uuid(value.source_trip_version_id, '来源行程版本', 'invalid_notebook'),
    source_plan_hash: digest(value.source_plan_hash, '来源行程摘要', 'invalid_notebook'),
    anchor: { kind: anchorKind, target_id: targetId, label }
  }
}

function matchExpectedIdentity(notebook: Notebook, expected: ExpectedNotebookIdentity, payloadSha256: string): void {
  if (
    (expected.server_id && notebook.server_id !== normalizedExpectedUuid(expected.server_id)) ||
    (expected.trip_id && notebook.trip_id !== normalizedExpectedUuid(expected.trip_id)) ||
    (expected.notebook_id && notebook.notebook_id !== normalizedExpectedUuid(expected.notebook_id)) ||
    (expected.revision !== undefined && notebook.revision !== expected.revision) ||
    (expected.payload_sha256 !== undefined && payloadSha256 !== expected.payload_sha256.toLowerCase())
  ) throw validationError('wrong_source', '个人记录不属于当前电脑、行程或修订')
}

function matchReceiptIdentity(receipt: Receipt, expected: ExpectedNotebookIdentity): void {
  if (
    (expected.server_id && receipt.server_id !== normalizedExpectedUuid(expected.server_id)) ||
    (expected.trip_id && receipt.trip_id !== normalizedExpectedUuid(expected.trip_id)) ||
    (expected.notebook_id && receipt.notebook_id !== normalizedExpectedUuid(expected.notebook_id)) ||
    (expected.revision !== undefined && receipt.revision !== expected.revision) ||
    (expected.payload_sha256 && receipt.payload_sha256 !== expected.payload_sha256.toLowerCase())
  ) throw validationError('wrong_source', '电脑备份回执与提交的笔记修订不匹配')
}

function normalizedExpectedUuid(value: string): string {
  const normalized = normalizeNotebookUuid(value)
  if (!normalized) throw validationError('wrong_source', '预期来源身份无效')
  return normalized
}

function rejectBlockedFields(value: unknown): void {
  if (Array.isArray(value)) {
    for (const item of value) rejectBlockedFields(item)
    return
  }
  if (!value || typeof value !== 'object') return
  for (const [key, item] of Object.entries(value)) {
    if (BLOCKED_FIELDS.has(key.toLowerCase())) throw validationError('invalid_notebook', '个人记录包含禁止保存的凭据字段')
    rejectBlockedFields(item)
  }
}

function object(value: unknown, message: string, code: NotebookValidationCode): Record<string, unknown> {
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw validationError(code, message)
  return value as Record<string, unknown>
}

function exactKeys(value: Record<string, unknown>, allowed: string[], message: string, code: NotebookValidationCode): void {
  const accepted = new Set(allowed)
  if (Object.keys(value).some(key => !accepted.has(key))) throw validationError(code, message)
}

function uuid(value: unknown, field: string, code: NotebookValidationCode): string {
  const normalized = normalizeNotebookUuid(value)
  if (!normalized) throw validationError(code, `${field}不是有效UUID`)
  return normalized
}

function digest(value: unknown, field: string, code: NotebookValidationCode): string {
  if (typeof value !== 'string' || !SHA256_PATTERN.test(value)) throw validationError(code, `${field}不是有效SHA-256`)
  return value.toLowerCase()
}

function positiveInteger(value: unknown, field: string, code: NotebookValidationCode): number {
  if (!Number.isSafeInteger(value) || (value as number) < 1) throw validationError(code, `${field}不是正安全整数`)
  return value as number
}

function timestamp(value: unknown, field: string, code: NotebookValidationCode): string {
  if (typeof value !== 'string' || !ISO_TIMESTAMP_PATTERN.test(value) || !Number.isFinite(Date.parse(value))) {
    throw validationError(code, `${field}必须是带时区的ISO时间`)
  }
  return value
}

function string(value: unknown, field: string, code: NotebookValidationCode): string {
  if (typeof value !== 'string') throw validationError(code, `${field}格式无效`)
  return value
}

function enumValue<const T extends readonly string[]>(value: unknown, allowed: T, field: string, code: NotebookValidationCode): T[number] {
  if (typeof value !== 'string' || !(allowed as readonly string[]).includes(value)) throw validationError(code, `${field}不支持`)
  return value as T[number]
}

function validationError(code: NotebookValidationCode, message: string): NotebookValidationError {
  return new NotebookValidationError(code, message)
}
