import { bytesToHex, utf8ToBytes } from '@noble/hashes/utils.js'
import { sha256 } from '@noble/hashes/sha2.js'
import type {
  Draft,
  InboxDeletionRecord,
  InboxReceipt,
  StoredDraftRecord,
  StoredInboxReceiptRecord,
  StoredInboxStatusRecord,
  StoredInboxSubmissionOutcomeRecord,
  StoredSubmissionRecord
} from './inbox-types'
import {
  assertBase64ForImage,
  assertInboxDeletionRecord,
  assertStoredDraftRecord,
  assertStoredInboxReceiptRecord,
  assertStoredInboxStatusRecord,
  assertStoredInboxSubmissionOutcomeRecord,
  assertStoredSubmissionRecord,
  assertSubmissionManifest,
  normalizeInboxUuid
} from './inbox-validation'
import type { Notebook, StoredNotebookRecord, StoredReceiptRecord } from './notebook-types'
import { assertStoredNotebookRecord, assertStoredReceiptRecord, normalizeNotebookUuid } from './notebook-validation'
import type { SnapshotPayload, StoredSnapshotRecord } from './snapshot-types'
import { assertStoredSnapshotRecord, normalizeSnapshotUuid } from './snapshot-validation'
import {
  PERSONAL_BACKUP_FORMAT,
  PERSONAL_BACKUP_SCHEMA_VERSION
} from './backup-types'
import type {
  PersonalBackupAsset,
  PersonalBackupCounts,
  PersonalBackupEnvelope,
  PersonalBackupExportBudget,
  PersonalBackupPayload,
  PersonalBackupPreview
} from './backup-types'

export const MAX_PERSONAL_BACKUP_FILE_BYTES = 64 * 1024 * 1024
export const MAX_PERSONAL_BACKUP_IMAGE_BYTES = 32 * 1024 * 1024
export const MAX_PERSONAL_BACKUP_RECORDS = 10_000
export const MAX_PERSONAL_BACKUP_DRAFTS = 100

const SHA256_PATTERN = /^[0-9a-f]{64}$/
const ISO_TIMESTAMP_PATTERN = /^\d{4}-\d{2}-\d{2}T.+(?:Z|[+-]\d{2}:\d{2})$/i

export type BackupValidationCode =
  | 'invalid_backup'
  | 'unsupported_schema'
  | 'invalid_hash'
  | 'duplicate_key'
  | 'duplicate_identity'
  | 'limit_exceeded'
  | 'file_too_large'
  | 'images_too_large'
  | 'record_limit'
  | 'orphan_record'
  | 'image_invalid'

export class BackupValidationError extends Error {
  constructor(readonly code: BackupValidationCode, message: string) {
    super(message)
    this.name = 'BackupValidationError'
  }
}

export function createBackupExportBudget(): PersonalBackupExportBudget {
  return { serialized_record_bytes: 0, item_count: 0, original_image_bytes: 0 }
}

/** Charge before retaining the normalized record in the aggregate package. */
export function chargeBackupRecord(budget: PersonalBackupExportBudget, value: unknown): void {
  let serialized: string
  try { serialized = JSON.stringify(value) }
  catch { throw new BackupValidationError('invalid_backup', '备份记录无法安全序列化') }
  if (typeof serialized !== 'string') throw new BackupValidationError('invalid_backup', '备份记录无法安全序列化')
  const bytes = utf8ToBytes(serialized).byteLength
  if (budget.item_count + 1 > MAX_PERSONAL_BACKUP_RECORDS) throw new BackupValidationError('record_limit', '备份记录数超过10000条安全上限；原资料未修改')
  if (budget.serialized_record_bytes + bytes > MAX_PERSONAL_BACKUP_FILE_BYTES) throw new BackupValidationError('file_too_large', '备份预计超过64 MiB文件上限；原资料未修改')
  budget.item_count += 1
  budget.serialized_record_bytes += bytes
}

export function preflightBackupImage(budget: PersonalBackupExportBudget, byteSize: number): void {
  if (!Number.isSafeInteger(byteSize) || byteSize < 1 || budget.original_image_bytes + byteSize > MAX_PERSONAL_BACKUP_IMAGE_BYTES) {
    throw new BackupValidationError('images_too_large', '原图总量超过32 MiB备份上限；没有截取图片，原资料未修改')
  }
  // Reserve the base64 row size before reading/encoding the source image.
  const encodedLength = 4 * Math.ceil(byteSize / 3)
  const rowEstimate = encodedLength + 256
  if (budget.item_count + 1 > MAX_PERSONAL_BACKUP_RECORDS) throw new BackupValidationError('record_limit', '备份记录数超过10000条安全上限；原资料未修改')
  if (budget.serialized_record_bytes + rowEstimate > MAX_PERSONAL_BACKUP_FILE_BYTES) throw new BackupValidationError('file_too_large', '备份文件预计超过64 MiB上限；原资料未修改')
  budget.original_image_bytes += byteSize
  budget.item_count += 1
  budget.serialized_record_bytes += rowEstimate
}

export function personalBackupPayloadSha256(payloadJson: string): string {
  return bytesToHex(sha256(utf8ToBytes(payloadJson)))
}

export function personalBackupFileSha256(bytes: Uint8Array): string {
  return bytesToHex(sha256(bytes))
}

export function createPersonalBackupEnvelope(
  payloadInput: unknown,
  backupId: string,
  createdAt: string
): { envelope: PersonalBackupEnvelope; bytes: Uint8Array; payload: PersonalBackupPayload; preview: PersonalBackupPreview } {
  const payload = assertPersonalBackupPayload(payloadInput)
  const id = requireUuid(backupId)
  if (backupId !== id) throw invalid('备份身份必须使用规范小写UUID')
  const created = timestamp(createdAt, '备份创建时间无效')
  const payloadJson = JSON.stringify(payload)
  const payloadBytes = utf8ToBytes(payloadJson)
  if (payloadBytes.byteLength > MAX_PERSONAL_BACKUP_FILE_BYTES) throw limit('备份内容超过64 MiB文件上限', 'file_too_large')
  const envelope: PersonalBackupEnvelope = {
    format: PERSONAL_BACKUP_FORMAT,
    schema_version: PERSONAL_BACKUP_SCHEMA_VERSION,
    backup_id: id,
    created_at: created,
    payload_json: payloadJson,
    payload_sha256: personalBackupPayloadSha256(payloadJson)
  }
  const fileText = JSON.stringify(envelope)
  const bytes = utf8ToBytes(fileText)
  if (bytes.byteLength > MAX_PERSONAL_BACKUP_FILE_BYTES) throw limit('备份文件超过64 MiB上限；没有删除或截取任何资料', 'file_too_large')
  const checked = assertPersonalBackupEnvelope(envelope, bytes.byteLength)
  return { envelope: checked.envelope, bytes, payload: checked.payload, preview: checked.preview }
}

export function parsePersonalBackupBytes(bytes: Uint8Array): { envelope: PersonalBackupEnvelope; payload: PersonalBackupPayload; preview: PersonalBackupPreview } {
  if (!(bytes instanceof Uint8Array) || bytes.byteLength < 1) throw invalid('备份文件为空')
  if (bytes.byteLength > MAX_PERSONAL_BACKUP_FILE_BYTES) throw limit('备份文件超过64 MiB上限', 'file_too_large')
  if (bytes.length >= 3 && bytes[0] === 0xef && bytes[1] === 0xbb && bytes[2] === 0xbf) throw invalid('备份文件必须是无BOM的UTF-8')
  let fileText: string
  try { fileText = new TextDecoder('utf-8', { fatal: true }).decode(bytes) }
  catch { throw invalid('备份文件不是有效UTF-8') }
  assertNoDuplicateJsonKeys(fileText)
  let parsed: unknown
  try { parsed = JSON.parse(fileText) as unknown }
  catch { throw invalid('备份文件不是有效JSON') }
  return assertPersonalBackupEnvelope(parsed, bytes.byteLength)
}

export function assertPersonalBackupEnvelope(
  input: unknown,
  fileSize?: number
): { envelope: PersonalBackupEnvelope; payload: PersonalBackupPayload; preview: PersonalBackupPreview } {
  const value = object(input, '备份外层格式无效')
  exactKeys(value, ['format', 'schema_version', 'backup_id', 'created_at', 'payload_json', 'payload_sha256'], '备份外层字段无效')
  if (value.format !== PERSONAL_BACKUP_FORMAT) throw invalid('文件不是行旅计划个人备份')
  if (value.schema_version !== PERSONAL_BACKUP_SCHEMA_VERSION) throw new BackupValidationError('unsupported_schema', '备份格式版本暂不支持')
  const backupId = requireUuid(value.backup_id)
  if (value.backup_id !== backupId) throw invalid('备份身份必须是规范小写UUID')
  const createdAt = timestamp(value.created_at, '备份创建时间无效')
  if (typeof value.payload_json !== 'string' || typeof value.payload_sha256 !== 'string') throw invalid('备份内容字段无效')
  const payloadBytes = utf8ToBytes(value.payload_json)
  if (payloadBytes.byteLength > MAX_PERSONAL_BACKUP_FILE_BYTES) throw limit('备份内容超过64 MiB上限', 'file_too_large')
  if (!SHA256_PATTERN.test(value.payload_sha256)) throw new BackupValidationError('invalid_hash', '备份内容摘要格式无效')
  if (personalBackupPayloadSha256(value.payload_json) !== value.payload_sha256) throw new BackupValidationError('invalid_hash', '备份内容摘要不匹配')
  assertNoDuplicateJsonKeys(value.payload_json)
  let parsed: unknown
  try { parsed = JSON.parse(value.payload_json) as unknown }
  catch { throw invalid('备份内容不是有效JSON') }
  const payload = assertPersonalBackupPayload(parsed)
  const envelope: PersonalBackupEnvelope = {
    format: PERSONAL_BACKUP_FORMAT,
    schema_version: PERSONAL_BACKUP_SCHEMA_VERSION,
    backup_id: backupId,
    created_at: createdAt,
    payload_json: value.payload_json,
    payload_sha256: value.payload_sha256
  }
  const computedFileSize = fileSize ?? utf8ToBytes(JSON.stringify(envelope)).byteLength
  if (computedFileSize > MAX_PERSONAL_BACKUP_FILE_BYTES) throw limit('备份文件超过64 MiB上限', 'file_too_large')
  return { envelope, payload, preview: createPreview(envelope, payload, computedFileSize) }
}

export function assertPersonalBackupPayload(input: unknown): PersonalBackupPayload {
  const value = object(input, '备份内容结构无效')
  exactKeys(value, ['schema_version', 'snapshots', 'notebooks', 'inbox'], '备份内容字段无效')
  if (value.schema_version !== PERSONAL_BACKUP_SCHEMA_VERSION) throw new BackupValidationError('unsupported_schema', '备份内容版本暂不支持')
  const snapshotsInput = array(value.snapshots, '快照历史无效')
  const notebooksInput = object(value.notebooks, '个人记录历史无效')
  exactKeys(notebooksInput, ['revisions', 'receipts'], '个人记录历史字段无效')
  const inboxInput = object(value.inbox, '资料收件箱无效')
  exactKeys(inboxInput, ['drafts', 'assets', 'submissions', 'outcomes', 'receipts', 'statuses', 'deletions'], '资料收件箱字段无效')
  const notebookRevisionsInput = array(notebooksInput.revisions, '个人记录修订历史无效')
  const notebookReceiptsInput = array(notebooksInput.receipts, '个人记录回执历史无效')
  const draftsInput = array(inboxInput.drafts, '草稿清单无效')
  const assetsInput = array(inboxInput.assets, '草稿原图清单无效')
  const submissionsInput = array(inboxInput.submissions, '固定提交清单无效')
  const outcomesInput = array(inboxInput.outcomes, '提交结果清单无效')
  const inboxReceiptsInput = array(inboxInput.receipts, '资料接收回执清单无效')
  const statusesInput = array(inboxInput.statuses, '处理状态清单无效')
  const deletionsInput = array(inboxInput.deletions, '草稿删除清单无效')
  const count = snapshotsInput.length + notebookRevisionsInput.length + notebookReceiptsInput.length + draftsInput.length + assetsInput.length + submissionsInput.length + outcomesInput.length + inboxReceiptsInput.length + statusesInput.length + deletionsInput.length
  if (count > MAX_PERSONAL_BACKUP_RECORDS) throw new BackupValidationError('record_limit', '备份记录数超过10000条安全上限')
  if (draftsInput.length > MAX_PERSONAL_BACKUP_DRAFTS) throw new BackupValidationError('record_limit', '有效草稿数超过100份安全上限')

  const snapshots = snapshotsInput.map(item => {
    const raw = object(item, '行程快照记录无效')
    assertNoDuplicateJsonKeys(String((raw.wire as Record<string, unknown> | undefined)?.payload_json ?? ''))
    return assertStoredSnapshotRecord(item).record
  })
  const revisions: StoredNotebookRecord[] = []
  const notebookModels: Notebook[] = []
  for (const item of notebookRevisionsInput) {
    const raw = object(item, '个人记录修订无效')
    assertNoDuplicateJsonKeys(String((raw.wire as Record<string, unknown> | undefined)?.payload_json ?? ''))
    const checked = assertStoredNotebookRecord(item)
    revisions.push(checked.record)
    notebookModels.push(checked.notebook)
  }
  const notebookReceipts = notebookReceiptsInput.map(item => assertStoredReceiptRecord(item))
  const drafts: StoredDraftRecord[] = []
  const draftModels = new Map<string, Draft>()
  for (const item of draftsInput) {
    const raw = object(item, '草稿记录无效')
    assertNoDuplicateJsonKeys(String((raw.wire as Record<string, unknown> | undefined)?.payload_json ?? ''))
    const checked = assertStoredDraftRecord(item)
    drafts.push(checked.record)
    draftModels.set(checked.draft.draft_id, checked.draft)
  }
  const assets = assetsInput.map((item, index) => assertAsset(item, index))
  const submissions: StoredSubmissionRecord[] = []
  for (const item of submissionsInput) {
    const raw = object(item, '固定提交记录无效')
    assertNoDuplicateJsonKeys(String(raw.manifest_json ?? ''))
    submissions.push(assertStoredSubmissionRecord(item))
  }
  const outcomes = outcomesInput.map(item => assertStoredInboxSubmissionOutcomeRecord(item))
  const inboxReceipts = inboxReceiptsInput.map(item => assertStoredInboxReceiptRecord(item))
  const statuses = statusesInput.map(item => assertStoredInboxStatusRecord(item))
  const deletions = deletionsInput.map(item => assertInboxDeletionRecord(item))

  const payload: PersonalBackupPayload = {
    schema_version: PERSONAL_BACKUP_SCHEMA_VERSION,
    snapshots,
    notebooks: { revisions, receipts: notebookReceipts },
    inbox: { drafts, assets, submissions, outcomes, receipts: inboxReceipts, statuses, deletions }
  }
  assertUniqueIdentities(payload)
  assertNotebookHistory(payload, notebookModels)
  assertInboxHistory(payload, draftModels)
  return payload
}

function assertUniqueIdentities(payload: PersonalBackupPayload): void {
  unique(payload.snapshots.map(record => {
    const p = assertStoredSnapshotRecord(record).payload
    return `${p.server_id}/${p.trip_id}/${p.trip_version_id}/${record.wire.payload_sha256}`
  }), '行程快照身份重复')
  const revisionIds = payload.notebooks.revisions.map(record => {
    const n = assertStoredNotebookRecord(record).notebook
    return `${n.server_id}/${n.trip_id}/${n.notebook_id}/${n.revision}`
  })
  unique(revisionIds, '个人记录修订身份重复')
  unique(payload.notebooks.receipts.map(record => {
    const r = assertStoredReceiptRecord(record).receipt
    return `${r.server_id}/${r.trip_id}/${r.notebook_id}/${r.revision}`
  }), '个人记录回执身份重复')
  unique(payload.inbox.drafts.map(record => assertStoredDraftRecord(record).draft.draft_id), '草稿身份重复')
  unique(payload.inbox.assets.map(asset => `${asset.draft_id}/${asset.asset_id}`), '草稿图片身份重复')
  unique(payload.inbox.submissions.map(record => `${manifestDraftId(record)}/${record.sequence}`), '提交序号身份重复')
  unique(payload.inbox.outcomes.map(record => `${record.draft_id}/${record.sequence}/${record.resolution}`), '提交结果身份重复')
  unique(payload.inbox.receipts.map(record => `${record.receipt.draft_id}/${record.receipt.server_id}`), '草稿接收回执冲突')
  unique(payload.inbox.statuses.map(record => {
    const status = assertStoredInboxStatusRecord(record).status
    return `${status.receipt.draft_id}/${status.receipt.server_id}/${status.receipt.manifest_sha256}/${status.checked_at}/${record.saved_at}`
  }), '处理状态身份重复')
  unique(payload.inbox.deletions.map(record => record.draft_id), '草稿删除标记身份重复')
}

function assertNotebookHistory(payload: PersonalBackupPayload, notebookModels: Notebook[]): void {
  const snapshots = new Map<string, SnapshotPayload[]>()
  for (const record of payload.snapshots) {
    const p = assertStoredSnapshotRecord(record).payload
    const key = `${p.server_id}/${p.trip_id}/${p.trip_version_id}/${p.plan_hash}`
    const matches = snapshots.get(key) ?? []
    matches.push(p)
    snapshots.set(key, matches)
  }
  const grouped = new Map<string, Notebook[]>()
  const revisionsByIdentity = new Map<string, StoredNotebookRecord>()
  const notebookLineagesByTrip = new Map<string, Set<string>>()
  for (let notebookIndex = 0; notebookIndex < notebookModels.length; notebookIndex += 1) {
    const notebook = notebookModels[notebookIndex]!
    const record = payload.notebooks.revisions[notebookIndex]!
    const key = `${notebook.server_id}/${notebook.trip_id}/${notebook.notebook_id}`
    const tripKey = `${notebook.server_id}/${notebook.trip_id}`
    const lineages = notebookLineagesByTrip.get(tripKey) ?? new Set<string>()
    lineages.add(notebook.notebook_id)
    notebookLineagesByTrip.set(tripKey, lineages)
    const items = grouped.get(key) ?? []
    items.push(notebook)
    grouped.set(key, items)
    revisionsByIdentity.set(`${key}/${notebook.revision}`, record)
    for (const entry of notebook.entries) {
      const sources = snapshots.get(`${notebook.server_id}/${notebook.trip_id}/${entry.source_trip_version_id}/${entry.source_plan_hash}`)
      if (!sources || sources.length === 0) throw new BackupValidationError('orphan_record', '个人记录引用的行程版本不在完整快照中')
      if (entry.anchor.kind === 'readiness' && !sources.some(source => source.readiness.items.some(item => item.id === entry.anchor.target_id))) {
        throw new BackupValidationError('orphan_record', '个人待办锚点在来源行程版本中不存在')
      }
    }
  }
  for (const lineages of notebookLineagesByTrip.values()) {
    if (lineages.size > 1) throw new BackupValidationError('duplicate_identity', '同一行程包含多个个人记录谱系，无法安全备份')
  }
  for (const [key, records] of grouped) {
    records.sort((a, b) => a.revision - b.revision)
    for (let i = 0; i < records.length; i += 1) {
      if (records[i]!.revision !== i + 1 || (i > 0 && Date.parse(records[i]!.updated_at) < Date.parse(records[i - 1]!.updated_at))) {
        throw new BackupValidationError('orphan_record', `个人记录历史不连续：${key}`)
      }
    }
  }
  for (const receiptRecord of payload.notebooks.receipts) {
    const receipt = assertStoredReceiptRecord(receiptRecord).receipt
    const key = `${receipt.server_id}/${receipt.trip_id}/${receipt.notebook_id}/${receipt.revision}`
    const matching = revisionsByIdentity.get(key)
    if (!matching || matching.wire.payload_sha256 !== receipt.payload_sha256) throw new BackupValidationError('orphan_record', '个人记录回执没有对应的不可变修订')
  }
}

function assertInboxHistory(payload: PersonalBackupPayload, draftsById: Map<string, Draft>): void {
  const deleted = new Set(payload.inbox.deletions.map(item => item.draft_id))
  const draftIds = new Set(payload.inbox.drafts.map(item => assertStoredDraftRecord(item).draft.draft_id))
  for (const id of deleted) if (draftIds.has(id)) throw new BackupValidationError('duplicate_identity', '已删除草稿不能同时作为有效草稿导出')
  const assetById = new Map<string, Set<string>>()
  for (const asset of payload.inbox.assets) {
    const draft = draftsById.get(asset.draft_id)
    if (!draft) throw new BackupValidationError('orphan_record', '草稿图片没有对应的有效草稿')
    const meta = draft.images.find(image => image.asset_id === asset.asset_id)
    if (!meta) throw new BackupValidationError('orphan_record', '草稿包含未声明的图片')
    const bytes = assertBase64ForImage(asset.data_base64, meta)
    bytes.fill(0)
    const ids = assetById.get(asset.draft_id) ?? new Set<string>()
    ids.add(asset.asset_id)
    assetById.set(asset.draft_id, ids)
  }
  for (const [draftId, draft] of draftsById) {
    const actual = assetById.get(draftId) ?? new Set<string>()
    if (actual.size !== draft.images.length || draft.images.some(image => !actual.has(image.asset_id))) {
      throw new BackupValidationError('orphan_record', '草稿原图缺失，整份备份已拒绝')
    }
  }

  const submissionsByDraft = new Map<string, StoredSubmissionRecord[]>()
  for (const submission of payload.inbox.submissions) {
    const draftId = manifestDraftId(submission)
    const draft = draftsById.get(draftId)
    if (!draft) throw new BackupValidationError('orphan_record', '固定提交意图没有对应草稿')
    const manifest = assertSubmissionManifest(JSON.parse(submission.manifest_json) as unknown, { draft, serverId: submission.server_id })
    if (manifest.draft_id !== draftId) throw new BackupValidationError('orphan_record', '固定提交意图草稿身份不匹配')
    const list = submissionsByDraft.get(draftId) ?? []
    list.push(submission)
    submissionsByDraft.set(draftId, list)
  }
  for (const [draftId, rows] of submissionsByDraft) {
    rows.sort((a, b) => a.sequence - b.sequence)
    if (rows.some((record, index) => record.sequence !== index + 1) || new Set(rows.map(row => row.server_id)).size > 1) {
      throw new BackupValidationError('orphan_record', `草稿固定提交序列不连续或电脑身份冲突：${draftId}`)
    }
  }

  const submissionByDraftSequence = new Map<string, StoredSubmissionRecord>()
  for (const submission of payload.inbox.submissions) submissionByDraftSequence.set(`${manifestDraftId(submission)}/${submission.sequence}`, submission)
  for (const outcome of payload.inbox.outcomes) {
    const submission = submissionByDraftSequence.get(`${outcome.draft_id}/${outcome.sequence}`)
    if (!submission || submission.server_id !== outcome.server_id || submission.manifest_sha256 !== outcome.manifest_sha256) {
      throw new BackupValidationError('orphan_record', '提交结果没有对应的固定提交意图')
    }
    // A later retry can succeed after an earlier explicit rejection. Preserve the
    // bounded outcome history; a matching receipt takes precedence in the UI.
  }
  for (const draft of payload.inbox.drafts) {
    const id = assertStoredDraftRecord(draft).draft.draft_id
    const submissions = submissionsByDraft.get(id) ?? []
    const receiptRecords = payload.inbox.receipts.filter(item => item.receipt.draft_id === id)
    if ((submissions.length === 0 && receiptRecords.length > 0) || receiptRecords.length > 1) {
      throw new BackupValidationError('orphan_record', '资料回执没有唯一固定提交意图')
    }
    if (receiptRecords.length === 1) {
      const receipt = assertStoredInboxReceiptRecord(receiptRecords[0]).receipt
      const latest = submissions.at(-1)
      if (!latest || receipt.server_id !== latest.server_id || receipt.manifest_sha256 !== latest.manifest_sha256) {
        throw new BackupValidationError('orphan_record', '资料回执与当前固定提交意图不匹配')
      }
    }
  }
  for (const receiptRecord of payload.inbox.receipts) {
    const receipt = assertStoredInboxReceiptRecord(receiptRecord).receipt
    const draft = draftsById.get(receipt.draft_id)
    if (!draft) throw new BackupValidationError('orphan_record', '资料接收回执没有对应的有效草稿')
    const submissions = submissionsByDraft.get(receipt.draft_id) ?? []
    const matching = submissions.find(item => item.server_id === receipt.server_id && item.manifest_sha256 === receipt.manifest_sha256)
    if (!matching) throw new BackupValidationError('orphan_record', '资料接收回执没有对应的固定提交意图')
    const manifest = assertSubmissionManifest(JSON.parse(matching.manifest_json) as unknown, { draft, serverId: matching.server_id })
    if (receipt.purpose !== manifest.purpose || receipt.target_kind !== (manifest.purpose === 'hotel_list' ? 'hotel_list_batch' : 'knowledge_item')) {
      throw new BackupValidationError('orphan_record', '资料接收回执与固定提交用途不匹配')
    }
  }
  for (const statusRecord of payload.inbox.statuses) {
    const status = assertStoredInboxStatusRecord(statusRecord).status
    const receipt = payload.inbox.receipts.find(item => item.receipt.draft_id === status.receipt.draft_id &&
      item.receipt.server_id === status.receipt.server_id && item.receipt.manifest_sha256 === status.receipt.manifest_sha256)
    if (!receipt || !sameInboxReceipt(assertStoredInboxReceiptRecord(receipt).receipt, status.receipt)) {
      throw new BackupValidationError('orphan_record', '处理状态没有对应的资料接收回执')
    }
  }
}

export function createPersonalBackupPreview(envelope: PersonalBackupEnvelope, payload: PersonalBackupPayload, fileSize: number): PersonalBackupPreview {
  return createPreview(envelope, payload, fileSize)
}

function createPreview(envelope: PersonalBackupEnvelope, payload: PersonalBackupPayload, fileSize: number): PersonalBackupPreview {
  const trips = new Set<string>()
  for (const record of payload.snapshots) {
    const snapshot = assertStoredSnapshotRecord(record).payload
    trips.add(`${snapshot.server_id}/${snapshot.trip_id}`)
  }
  const counts: PersonalBackupCounts = {
    snapshots: payload.snapshots.length,
    notebook_revisions: payload.notebooks.revisions.length,
    notebook_receipts: payload.notebooks.receipts.length,
    drafts: payload.inbox.drafts.length,
    assets: payload.inbox.assets.length,
    submissions: payload.inbox.submissions.length,
    outcomes: payload.inbox.outcomes.length,
    inbox_receipts: payload.inbox.receipts.length,
    statuses: payload.inbox.statuses.length,
    deletions: payload.inbox.deletions.length,
    original_image_bytes: payload.inbox.assets.reduce((sum, asset) => sum + Math.floor(asset.data_base64.length * 3 / 4) - base64Padding(asset.data_base64), 0)
  }
  return {
    format: PERSONAL_BACKUP_FORMAT,
    schema_version: PERSONAL_BACKUP_SCHEMA_VERSION,
    backup_id: envelope.backup_id,
    created_at: envelope.created_at,
    payload_sha256: envelope.payload_sha256,
    file_size: fileSize,
    counts,
    trip_count: trips.size
  }
}

function assertAsset(input: unknown, index: number): PersonalBackupAsset {
  const value = object(input, `第${index + 1}个草稿图片记录无效`)
  exactKeys(value, ['draft_id', 'asset_id', 'data_base64'], '草稿图片记录字段无效')
  const draftId = requireUuid(value.draft_id)
  const assetId = requireUuid(value.asset_id)
  if (typeof value.data_base64 !== 'string') throw invalid('草稿图片不是标准base64')
  return { draft_id: draftId, asset_id: assetId, data_base64: value.data_base64 }
}

export function assertNoDuplicateJsonKeys(source: string): void {
  let index = 0
  let nodes = 0
  const whitespace = () => { while (index < source.length && /[\u0009\u000a\u000d\u0020]/.test(source[index]!)) index += 1 }
  const stringToken = (): string => {
    const start = index
    if (source[index] !== '"') throw invalid('JSON字符串格式无效')
    index += 1
    while (index < source.length) {
      const char = source[index++]!
      if (char === '"') {
        try { return JSON.parse(source.slice(start, index)) as string }
        catch { throw invalid('JSON字符串转义无效') }
      }
      if (char === '\\') {
        if (index >= source.length) throw invalid('JSON字符串转义无效')
        const escape = source[index++]!
        if (escape === 'u') index += 4
      }
    }
    throw invalid('JSON字符串未闭合')
  }
  const value = (depth: number): void => {
    if (depth > 128 || ++nodes > 2_000_000) throw limit('备份JSON结构过深或项目过多')
    whitespace()
    const token = source[index]
    if (token === '{') {
      index += 1
      whitespace()
      const keys = new Set<string>()
      if (source[index] === '}') { index += 1; return }
      while (index < source.length) {
        whitespace()
        const key = stringToken()
        if (keys.has(key)) throw new BackupValidationError('duplicate_key', '备份JSON包含重复字段，整份文件已拒绝')
        keys.add(key)
        whitespace()
        if (source[index++] !== ':') throw invalid('JSON对象字段格式无效')
        value(depth + 1)
        whitespace()
        const separator = source[index++]
        if (separator === '}') return
        if (separator !== ',') throw invalid('JSON对象分隔符无效')
      }
      throw invalid('JSON对象未闭合')
    }
    if (token === '[') {
      index += 1
      whitespace()
      if (source[index] === ']') { index += 1; return }
      while (index < source.length) {
        value(depth + 1)
        whitespace()
        const separator = source[index++]
        if (separator === ']') return
        if (separator !== ',') throw invalid('JSON数组分隔符无效')
      }
      throw invalid('JSON数组未闭合')
    }
    if (token === '"') { stringToken(); return }
    const start = index
    while (index < source.length && !/[\s,\]}]/.test(source[index]!)) index += 1
    if (start === index) throw invalid('JSON值格式无效')
  }
  value(0)
  whitespace()
  if (index !== source.length) throw invalid('JSON尾部包含额外内容')
}

export function snapshotRestoreTargetKey(record: StoredSnapshotRecord): string {
  const p = assertStoredSnapshotRecord(record).payload
  return `snapshot:${p.server_id}/${p.trip_id}/${p.trip_version_id}/${record.wire.payload_sha256}`
}

export function notebookRevisionRestoreTargetKey(record: StoredNotebookRecord): string {
  const n = assertStoredNotebookRecord(record).notebook
  return `notebook-revision:${n.server_id}/${n.trip_id}/${n.notebook_id}/${n.revision}`
}

export function notebookReceiptRestoreTargetKey(record: StoredReceiptRecord): string {
  const r = assertStoredReceiptRecord(record).receipt
  return `notebook-receipt:${r.server_id}/${r.trip_id}/${r.notebook_id}/${r.revision}`
}

export function inboxDraftRestoreTargetKey(draftId: string): string {
  const id = normalizeInboxUuid(draftId)
  if (!id) throw invalid('备份草稿身份无效')
  return `inbox-draft:${id}`
}

export function inboxSubmissionRestoreTargetKey(record: StoredSubmissionRecord): string {
  const checked = assertStoredSubmissionRecord(record)
  return `inbox-submission:${manifestDraftId(checked)}/${checked.sequence}`
}

export function inboxOutcomeRestoreTargetKey(record: StoredInboxSubmissionOutcomeRecord): string {
  const checked = assertStoredInboxSubmissionOutcomeRecord(record)
  return `inbox-outcome:${checked.draft_id}/${checked.sequence}/${checked.resolution}`
}

export function inboxReceiptRestoreTargetKey(record: StoredInboxReceiptRecord): string {
  const checked = assertStoredInboxReceiptRecord(record).receipt
  return `inbox-receipt:${checked.draft_id}/${checked.server_id}/${checked.manifest_sha256}`
}

export function inboxStatusRestoreTargetKey(record: StoredInboxStatusRecord): string {
  const checked = assertStoredInboxStatusRecord(record)
  const status = checked.status
  return `inbox-status:${status.receipt.draft_id}/${status.receipt.server_id}/${status.receipt.manifest_sha256}/${status.checked_at}/${checked.saved_at}`
}

export function inboxDeletionRestoreTargetKey(record: InboxDeletionRecord): string {
  const checked = assertInboxDeletionRecord(record)
  return `inbox-deletion:${checked.draft_id}`
}

function sameInboxReceipt(left: InboxReceipt, right: InboxReceipt): boolean {
  return left.schema_version === right.schema_version && left.receipt_id === right.receipt_id && left.server_id === right.server_id &&
    left.draft_id === right.draft_id && left.manifest_sha256 === right.manifest_sha256 && left.purpose === right.purpose &&
    left.target_kind === right.target_kind && left.target_id === right.target_id && left.initial_job_id === right.initial_job_id &&
    left.received_at === right.received_at && left.status === right.status
}

function manifestDraftId(record: StoredSubmissionRecord): string {
  try { return assertStoredSubmissionRecord(record).manifest_json && (JSON.parse(record.manifest_json) as { draft_id: string }).draft_id }
  catch { throw invalid('固定提交意图无法读取草稿身份') }
}

function array(input: unknown, message: string): unknown[] {
  if (!Array.isArray(input)) throw invalid(message)
  return input
}

function object(input: unknown, message: string): Record<string, unknown> {
  if (!input || typeof input !== 'object' || Array.isArray(input)) throw invalid(message)
  return input as Record<string, unknown>
}

function exactKeys(value: Record<string, unknown>, keys: string[], message: string): void {
  const expected = new Set(keys)
  if (Object.keys(value).some(key => !expected.has(key)) || keys.some(key => !Object.prototype.hasOwnProperty.call(value, key))) throw invalid(message)
}

function unique(values: string[], message: string): void {
  if (new Set(values).size !== values.length) throw new BackupValidationError('duplicate_identity', message)
}

function requireUuid(value: unknown): string {
  const normalized = normalizeSnapshotUuid(value) ?? normalizeNotebookUuid(value) ?? normalizeInboxUuid(value)
  if (!normalized) throw invalid('备份记录包含无效UUID')
  return normalized
}

function timestamp(value: unknown, message: string): string {
  if (typeof value !== 'string' || !ISO_TIMESTAMP_PATTERN.test(value) || !Number.isFinite(Date.parse(value))) throw invalid(message)
  return value
}

function base64Padding(value: string): number { return value.endsWith('==') ? 2 : value.endsWith('=') ? 1 : 0 }
function invalid(message: string): BackupValidationError { return new BackupValidationError('invalid_backup', message) }
function limit(message: string, code: BackupValidationCode = 'limit_exceeded'): BackupValidationError { return new BackupValidationError(code, message) }
