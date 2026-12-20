import { bytesToHex, utf8ToBytes } from '@noble/hashes/utils.js'
import { sha256 } from '@noble/hashes/sha2.js'
import type {
  Draft,
  DraftWire,
  InboxDeletionRecord,
  InboxDraftStatus,
  InboxImageLimits,
  InboxImageMeta,
  InboxMimeType,
  InboxOptions,
  InboxReceipt,
  SubmissionManifest,
  StoredDraftRecord,
  StoredInboxReceiptRecord,
  StoredInboxStatusRecord,
  StoredInboxSubmissionOutcomeRecord,
  StoredSubmissionRecord
} from './inbox-types'

export const INBOX_MAX_DRAFTS = 100
export const INBOX_MAX_LOCAL_BYTES = 512 * 1024 * 1024
export const INBOX_MAX_IMAGES = 4
export const INBOX_MAX_HOTEL_IMAGES = 3
export const INBOX_MAX_IMAGE_BYTES = 10 * 1024 * 1024
export const INBOX_MAX_TOTAL_BYTES = 16 * 1024 * 1024
export const INBOX_MAX_PIXELS = 25_000_000
export const INBOX_MAX_DRAFT_JSON_BYTES = 1024 * 1024
export const INBOX_MAX_MANIFEST_JSON_BYTES = 1024 * 1024

const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/
const SHA256_PATTERN = /^[0-9a-f]{64}$/
const ISO_TIMESTAMP_PATTERN = /^\d{4}-\d{2}-\d{2}T.+(?:Z|[+-]\d{2}:\d{2})$/i
const MIME_TYPES = new Set<InboxMimeType>(['image/jpeg', 'image/png', 'image/webp'])
const SAFE_STATUS_MESSAGES = new Set([
  '电脑已接收，等待处理。',
  '电脑正在处理。',
  '处理完成，需在电脑审核结果。',
  '处理成功。',
  '处理失败；原资料仍保留在手机，可在电脑查看。',
  '电脑已接收，但对应资料已被回收或删除。',
  '暂时无法确认处理状态，请稍后刷新。'
])

export type InboxValidationCode =
  | 'invalid_draft'
  | 'invalid_asset'
  | 'invalid_submission'
  | 'invalid_receipt'
  | 'invalid_status'
  | 'invalid_options'
  | 'invalid_wire'
  | 'unsupported_schema'
  | 'invalid_hash'
  | 'wrong_source'
  | 'limit_exceeded'

export class InboxValidationError extends Error {
  constructor(readonly code: InboxValidationCode, message: string) {
    super(message)
    this.name = 'InboxValidationError'
  }
}

export function normalizeInboxUuid(value: unknown): string | null {
  return typeof value === 'string' && UUID_PATTERN.test(value) ? value : null
}

export function isInboxUuid(value: unknown): value is string {
  return normalizeInboxUuid(value) !== null
}

export function inboxPayloadSha256(payloadJson: string): string {
  return bytesToHex(sha256(utf8ToBytes(payloadJson)))
}

export function inboxBytesSha256(bytes: Uint8Array): string {
  return bytesToHex(sha256(bytes))
}

export function assertDraft(input: unknown, expectedDraftId?: string): Draft {
  const value = object(input, '本机草稿格式无效', 'invalid_draft')
  exactKeys(value, ['schema_version', 'draft_id', 'created_at', 'purpose_hint', 'input_type', 'text', 'city_hint', 'images'], '本机草稿字段无效', 'invalid_draft')
  if (value.schema_version !== 1) throw validationError('unsupported_schema', '本机草稿版本暂不支持')
  const draftId = uuid(value.draft_id, '草稿身份无效', 'invalid_draft')
  if (expectedDraftId && draftId !== expectedDraftId) throw validationError('wrong_source', '草稿身份与本机记录不匹配')
  const createdAt = timestamp(value.created_at, '草稿创建时间无效', 'invalid_draft')
  if (!['knowledge', 'hotel', 'undecided'].includes(String(value.purpose_hint))) throw validationError('invalid_draft', '草稿用途提示无效')
  if (value.input_type !== 'text' && value.input_type !== 'images') throw validationError('invalid_draft', '草稿类型无效')
  const cityHint = optionalText(value.city_hint, 100, '城市提示无效', 'invalid_draft')
  if (!Array.isArray(value.images)) throw validationError('invalid_draft', '草稿图片清单无效')
  const images = value.images.map((item, index) => assertImageMeta(item, index))
  if (images.length > INBOX_MAX_IMAGES) throw validationError('limit_exceeded', '每份草稿最多保存4张图片')
  const ids = new Set<string>()
  let totalBytes = 0
  for (const image of images) {
    if (ids.has(image.asset_id)) throw validationError('invalid_draft', '草稿图片身份重复')
    ids.add(image.asset_id)
    totalBytes += image.byte_size
  }
  if (totalBytes > INBOX_MAX_TOTAL_BYTES) throw validationError('limit_exceeded', '每份草稿图片总量超过16 MiB')

  let text: string | null
  if (value.input_type === 'text') {
    if (images.length !== 0 || typeof value.text !== 'string' || !value.text.trim() || codePointLength(value.text) > 200_000) {
      throw validationError('invalid_draft', '文字草稿内容无效或超过20万字')
    }
    text = value.text
  } else {
    if (value.text !== null || images.length < 1) throw validationError('invalid_draft', '图片草稿内容无效')
    text = null
  }

  const draft: Draft = {
    schema_version: 1,
    draft_id: draftId,
    created_at: createdAt,
    purpose_hint: value.purpose_hint as Draft['purpose_hint'],
    input_type: value.input_type,
    text,
    city_hint: cityHint,
    images
  }
  if (utf8ToBytes(JSON.stringify(draft)).byteLength > INBOX_MAX_DRAFT_JSON_BYTES) {
    throw validationError('limit_exceeded', '草稿清单超过1 MiB')
  }
  return draft
}

export function createDraftWire(draft: Draft): DraftWire {
  const checked = assertDraft(draft)
  const payload_json = JSON.stringify(checked)
  if (utf8ToBytes(payload_json).byteLength > INBOX_MAX_DRAFT_JSON_BYTES) throw validationError('limit_exceeded', '草稿清单超过1 MiB')
  return { schema_version: 1, payload_json, payload_sha256: inboxPayloadSha256(payload_json) }
}

export function assertDraftWire(input: unknown, expectedDraftId?: string): { wire: DraftWire; draft: Draft } {
  const value = object(input, '草稿wire格式无效', 'invalid_wire')
  exactKeys(value, ['schema_version', 'payload_json', 'payload_sha256'], '草稿wire字段无效', 'invalid_wire')
  if (value.schema_version !== 1) throw validationError('unsupported_schema', '草稿wire版本暂不支持')
  if (typeof value.payload_json !== 'string' || typeof value.payload_sha256 !== 'string') throw validationError('invalid_wire', '草稿wire字段无效')
  if (utf8ToBytes(value.payload_json).byteLength > INBOX_MAX_DRAFT_JSON_BYTES) throw validationError('limit_exceeded', '草稿清单超过1 MiB')
  assertHash(value.payload_sha256, '草稿摘要格式无效')
  if (inboxPayloadSha256(value.payload_json) !== value.payload_sha256) throw validationError('invalid_hash', '草稿摘要与原文不匹配')
  let parsed: unknown
  try { parsed = JSON.parse(value.payload_json) as unknown }
  catch { throw validationError('invalid_draft', '草稿不是有效JSON') }
  const draft = assertDraft(parsed, expectedDraftId)
  return { wire: { schema_version: 1, payload_json: value.payload_json, payload_sha256: value.payload_sha256 }, draft }
}

export function assertStoredDraftRecord(input: unknown, expectedDraftId?: string): { record: StoredDraftRecord; draft: Draft } {
  const value = object(input, '本机草稿记录格式无效', 'invalid_draft')
  exactKeys(value, ['storage_schema_version', 'saved_at', 'wire'], '本机草稿记录字段无效', 'invalid_draft')
  if (value.storage_schema_version !== 1) throw validationError('unsupported_schema', '本机草稿记录版本暂不支持')
  const savedAt = timestamp(value.saved_at, '本机保存时间无效', 'invalid_draft')
  const checked = assertDraftWire(value.wire, expectedDraftId)
  return {
    record: { storage_schema_version: 1, saved_at: savedAt, wire: checked.wire },
    draft: checked.draft
  }
}

export function assertSubmissionManifest(input: unknown, expected?: { draft?: Draft; serverId?: string }): SubmissionManifest {
  const value = object(input, '提交意图格式无效', 'invalid_submission')
  exactKeys(value, ['schema_version', 'draft_id', 'server_id', 'purpose', 'created_at', 'text', 'images', 'knowledge', 'hotel'], '提交意图字段无效', 'invalid_submission')
  if (value.schema_version !== 1) throw validationError('unsupported_schema', '提交意图版本暂不支持')
  const draftId = uuid(value.draft_id, '提交草稿身份无效', 'invalid_submission')
  const serverId = uuid(value.server_id, '目标电脑身份无效', 'invalid_submission')
  if (expected?.draft && draftId !== expected.draft.draft_id) throw validationError('wrong_source', '提交意图引用了另一份草稿')
  if (expected?.serverId && serverId !== expected.serverId) throw validationError('wrong_source', '提交意图绑定的电脑不匹配')
  const purpose = value.purpose
  if (!['knowledge_text', 'knowledge_images', 'hotel_list'].includes(String(purpose))) throw validationError('invalid_submission', '提交用途无效')
  const createdAt = timestamp(value.created_at, '提交创建时间无效', 'invalid_submission')
  if (!Array.isArray(value.images)) throw validationError('invalid_submission', '提交图片清单无效')
  const images = value.images.map((item, index) => assertImageMeta(item, index))
  const ids = new Set<string>()
  if (images.length > INBOX_MAX_IMAGES) throw validationError('limit_exceeded', '提交图片数量超过限制')
  let totalBytes = 0
  for (const image of images) {
    if (ids.has(image.asset_id)) throw validationError('invalid_submission', '提交图片身份重复')
    ids.add(image.asset_id)
    totalBytes += image.byte_size
  }
  if (totalBytes > INBOX_MAX_TOTAL_BYTES) throw validationError('limit_exceeded', '提交图片总量超过16 MiB')

  const knowledge = value.knowledge === null ? null : assertKnowledgeMeta(value.knowledge)
  const hotel = value.hotel === null ? null : assertHotelMeta(value.hotel)
  let text: string | null
  if (purpose === 'knowledge_text') {
    if (!knowledge || hotel || images.length || typeof value.text !== 'string' || !value.text.trim() || codePointLength(value.text) > 200_000) {
      throw validationError('invalid_submission', '知识文字提交内容无效')
    }
    text = value.text
  } else if (purpose === 'knowledge_images') {
    if (!knowledge || hotel || images.length < 1 || value.text !== null) throw validationError('invalid_submission', '知识图片提交内容无效')
    text = null
  } else {
    if (!hotel || knowledge || images.length < 1 || images.length > INBOX_MAX_HOTEL_IMAGES || value.text !== null) {
      throw validationError('invalid_submission', '酒店图片提交内容无效')
    }
    text = null
  }
  if (expected?.draft) {
    const draft = expected.draft
    if (createdAt !== draft.created_at || text !== draft.text || !sameImages(images, draft.images)) {
      throw validationError('wrong_source', '提交意图与已保存草稿字节清单不一致')
    }
    if (purpose === 'knowledge_text' && draft.input_type !== 'text') throw validationError('wrong_source', '图片草稿不能作为知识文字提交')
    if (purpose === 'knowledge_images' && draft.input_type !== 'images') throw validationError('wrong_source', '文字草稿不能作为知识图片提交')
    if (purpose === 'hotel_list' && draft.input_type !== 'images') throw validationError('wrong_source', '文字草稿不能作为酒店截图提交')
  }
  const manifest: SubmissionManifest = {
    schema_version: 1,
    draft_id: draftId,
    server_id: serverId,
    purpose: purpose as SubmissionManifest['purpose'],
    created_at: createdAt,
    text,
    images,
    knowledge,
    hotel
  }
  if (utf8ToBytes(JSON.stringify(manifest)).byteLength > INBOX_MAX_MANIFEST_JSON_BYTES) throw validationError('limit_exceeded', '提交清单超过1 MiB')
  return manifest
}

export function assertStoredSubmissionRecord(input: unknown, expectedDraftId?: string): StoredSubmissionRecord {
  const value = object(input, '提交意图本机记录无效', 'invalid_submission')
  exactKeys(value, ['storage_schema_version', 'saved_at', 'sequence', 'server_id', 'manifest_json', 'manifest_sha256'], '提交意图本机记录字段无效', 'invalid_submission')
  if (value.storage_schema_version !== 1) throw validationError('unsupported_schema', '提交意图本机记录版本暂不支持')
  const savedAt = timestamp(value.saved_at, '提交意图保存时间无效', 'invalid_submission')
  const sequence = positiveInteger(value.sequence, '提交意图序号无效', 'invalid_submission')
  const serverId = uuid(value.server_id, '提交电脑身份无效', 'invalid_submission')
  if (typeof value.manifest_json !== 'string' || utf8ToBytes(value.manifest_json).byteLength > INBOX_MAX_MANIFEST_JSON_BYTES) {
    throw validationError('invalid_submission', '提交意图JSON无效')
  }
  assertHash(value.manifest_sha256, '提交意图摘要格式无效')
  if (inboxPayloadSha256(value.manifest_json) !== value.manifest_sha256) throw validationError('invalid_hash', '提交意图摘要不匹配')
  let parsed: unknown
  try { parsed = JSON.parse(value.manifest_json) as unknown }
  catch { throw validationError('invalid_submission', '提交意图不是有效JSON') }
  const manifest = assertSubmissionManifest(parsed, { serverId })
  if (expectedDraftId && manifest.draft_id !== expectedDraftId) throw validationError('wrong_source', '提交意图引用了另一份草稿')
  return {
    storage_schema_version: 1,
    saved_at: savedAt,
    sequence,
    server_id: serverId,
    manifest_json: value.manifest_json,
    manifest_sha256: value.manifest_sha256
  }
}

export function assertInboxReceipt(input: unknown, expected?: { draftId?: string; serverId?: string; manifestSha256?: string; purpose?: SubmissionManifest['purpose'] }): InboxReceipt {
  const value = object(input, '电脑接收回执格式无效', 'invalid_receipt')
  exactKeys(value, ['schema_version', 'receipt_id', 'server_id', 'draft_id', 'manifest_sha256', 'purpose', 'target_kind', 'target_id', 'initial_job_id', 'received_at', 'status'], '电脑接收回执字段无效', 'invalid_receipt')
  if (value.schema_version !== 1) throw validationError('unsupported_schema', '电脑接收回执版本暂不支持')
  const receiptId = uuid(value.receipt_id, '接收回执身份无效', 'invalid_receipt')
  const serverId = uuid(value.server_id, '接收电脑身份无效', 'invalid_receipt')
  const draftId = uuid(value.draft_id, '接收草稿身份无效', 'invalid_receipt')
  const targetId = uuid(value.target_id, '电脑资料身份无效', 'invalid_receipt')
  const jobId = uuid(value.initial_job_id, '电脑任务身份无效', 'invalid_receipt')
  const manifestSha256 = hash(value.manifest_sha256, '回执提交摘要无效')
  if (!['knowledge_text', 'knowledge_images', 'hotel_list'].includes(String(value.purpose))) throw validationError('invalid_receipt', '回执用途无效')
  const purpose = value.purpose as InboxReceipt['purpose']
  const targetKind = value.target_kind
  if ((purpose === 'hotel_list' && targetKind !== 'hotel_list_batch') || (purpose !== 'hotel_list' && targetKind !== 'knowledge_item')) {
    throw validationError('invalid_receipt', '回执目标类型与用途不匹配')
  }
  if (value.status !== 'received') throw validationError('invalid_receipt', '电脑未返回有效的已接收回执')
  const receivedAt = timestamp(value.received_at, '接收时间无效', 'invalid_receipt')
  if (expected?.draftId && draftId !== expected.draftId) throw validationError('wrong_source', '回执引用了另一份草稿')
  if (expected?.serverId && serverId !== expected.serverId) throw validationError('wrong_source', '回执来自另一台电脑')
  if (expected?.manifestSha256 && manifestSha256 !== expected.manifestSha256) throw validationError('wrong_source', '回执与固定提交意图不匹配')
  if (expected?.purpose && purpose !== expected.purpose) throw validationError('wrong_source', '回执用途与固定提交意图不匹配')
  return {
    schema_version: 1,
    receipt_id: receiptId,
    server_id: serverId,
    draft_id: draftId,
    manifest_sha256: manifestSha256,
    purpose,
    target_kind: targetKind as InboxReceipt['target_kind'],
    target_id: targetId,
    initial_job_id: jobId,
    received_at: receivedAt,
    status: 'received'
  }
}

export function assertStoredInboxReceiptRecord(input: unknown, expected?: Parameters<typeof assertInboxReceipt>[1]): StoredInboxReceiptRecord {
  const value = object(input, '本机接收回执记录无效', 'invalid_receipt')
  exactKeys(value, ['storage_schema_version', 'saved_at', 'receipt'], '本机接收回执记录字段无效', 'invalid_receipt')
  if (value.storage_schema_version !== 1) throw validationError('unsupported_schema', '本机接收回执记录版本暂不支持')
  return { storage_schema_version: 1, saved_at: timestamp(value.saved_at, '回执本机保存时间无效', 'invalid_receipt'), receipt: assertInboxReceipt(value.receipt, expected) }
}

export function assertInboxDraftStatus(input: unknown, expectedReceipt?: InboxReceipt): InboxDraftStatus {
  const value = object(input, '电脑处理状态格式无效', 'invalid_status')
  exactKeys(value, ['schema_version', 'receipt', 'checked_at', 'processing_state', 'message'], '电脑处理状态字段无效', 'invalid_status')
  if (value.schema_version !== 1) throw validationError('unsupported_schema', '电脑处理状态版本暂不支持')
  const receipt = assertInboxReceipt(value.receipt, expectedReceipt && {
    draftId: expectedReceipt.draft_id,
    serverId: expectedReceipt.server_id,
    manifestSha256: expectedReceipt.manifest_sha256,
    purpose: expectedReceipt.purpose
  })
  const checkedAt = timestamp(value.checked_at, '状态更新时间无效', 'invalid_status')
  if (!['queued', 'processing', 'needs_review', 'succeeded', 'failed', 'deleted', 'unknown'].includes(String(value.processing_state))) {
    throw validationError('invalid_status', '电脑处理状态无效')
  }
  if (typeof value.message !== 'string' || !SAFE_STATUS_MESSAGES.has(value.message)) throw validationError('invalid_status', '电脑处理说明不是安全固定文案')
  return {
    schema_version: 1,
    receipt,
    checked_at: checkedAt,
    processing_state: value.processing_state as InboxDraftStatus['processing_state'],
    message: value.message
  }
}

export function assertStoredInboxStatusRecord(input: unknown, expectedReceipt?: InboxReceipt): StoredInboxStatusRecord {
  const value = object(input, '本机处理状态记录无效', 'invalid_status')
  exactKeys(value, ['storage_schema_version', 'saved_at', 'status'], '本机处理状态记录字段无效', 'invalid_status')
  if (value.storage_schema_version !== 1) throw validationError('unsupported_schema', '本机处理状态记录版本暂不支持')
  return { storage_schema_version: 1, saved_at: timestamp(value.saved_at, '状态保存时间无效', 'invalid_status'), status: assertInboxDraftStatus(value.status, expectedReceipt) }
}

export function assertStoredInboxSubmissionOutcomeRecord(
  input: unknown,
  expectedDraftId?: string
): StoredInboxSubmissionOutcomeRecord {
  const value = object(input, '本机提交结果记录无效', 'invalid_submission')
  exactKeys(value, ['storage_schema_version', 'saved_at', 'sequence', 'draft_id', 'server_id', 'manifest_sha256', 'resolution'], '本机提交结果记录字段无效', 'invalid_submission')
  if (value.storage_schema_version !== 1) throw validationError('unsupported_schema', '本机提交结果记录版本暂不支持')
  const draftId = uuid(value.draft_id, '提交草稿身份无效', 'invalid_submission')
  if (expectedDraftId && draftId !== expectedDraftId) throw validationError('wrong_source', '提交结果引用了另一份草稿')
  const resolution = value.resolution
  if (resolution !== 'context_stale' && resolution !== 'rejected') throw validationError('invalid_submission', '提交结果类型无效')
  return {
    storage_schema_version: 1,
    saved_at: timestamp(value.saved_at, '提交结果保存时间无效', 'invalid_submission'),
    sequence: positiveInteger(value.sequence, '提交结果序号无效'),
    draft_id: draftId,
    server_id: uuid(value.server_id, '提交结果电脑身份无效', 'invalid_submission'),
    manifest_sha256: hash(value.manifest_sha256, '提交结果摘要无效'),
    resolution
  }
}

export function assertInboxDeletionRecord(input: unknown, expectedDraftId?: string): InboxDeletionRecord {
  const value = object(input, '本机删除标记无效', 'invalid_draft')
  exactKeys(value, ['storage_schema_version', 'saved_at', 'draft_id', 'deleted_at'], '本机删除标记字段无效', 'invalid_draft')
  if (value.storage_schema_version !== 1) throw validationError('unsupported_schema', '本机删除标记版本暂不支持')
  const draftId = uuid(value.draft_id, '删除标记草稿身份无效', 'invalid_draft')
  if (expectedDraftId && draftId !== expectedDraftId) throw validationError('wrong_source', '删除标记引用了另一份草稿')
  return {
    storage_schema_version: 1,
    saved_at: timestamp(value.saved_at, '删除标记保存时间无效', 'invalid_draft'),
    draft_id: draftId,
    deleted_at: timestamp(value.deleted_at, '草稿删除时间无效', 'invalid_draft')
  }
}

export function assertInboxOptions(input: unknown): InboxOptions {
  const value = object(input, '电脑收件箱选项无效', 'invalid_options')
  exactKeys(value, ['schema_version', 'server_id', 'knowledge_images_enabled', 'hotel_images_enabled', 'knowledge_limits', 'hotel_limits', 'hotel_targets'], '电脑收件箱选项字段无效', 'invalid_options')
  if (value.schema_version !== 1) throw validationError('unsupported_schema', '电脑收件箱选项版本暂不支持')
  const serverId = uuid(value.server_id, '电脑身份无效', 'invalid_options')
  if (typeof value.knowledge_images_enabled !== 'boolean' || typeof value.hotel_images_enabled !== 'boolean') throw validationError('invalid_options', '电脑收件箱能力标记无效')
  const knowledgeLimits = assertLimits(value.knowledge_limits, 'knowledge')
  const hotelLimits = assertLimits(value.hotel_limits, 'hotel')
  if (!Array.isArray(value.hotel_targets) || value.hotel_targets.length > 50) throw validationError('limit_exceeded', '酒店目标数量超过上限')
  const hotelTargets = value.hotel_targets.map(assertHotelTarget)
  const targetIds = new Set<string>()
  for (const target of hotelTargets) {
    if (targetIds.has(target.session_id)) throw validationError('invalid_options', '酒店目标身份重复')
    targetIds.add(target.session_id)
  }
  return {
    schema_version: 1,
    server_id: serverId,
    knowledge_images_enabled: value.knowledge_images_enabled,
    hotel_images_enabled: value.hotel_images_enabled,
    knowledge_limits: knowledgeLimits,
    hotel_limits: hotelLimits,
    hotel_targets: hotelTargets
  }
}

export function assertImageMeta(input: unknown, index = 0): InboxImageMeta {
  const value = object(input, `第${index + 1}张图片元数据无效`, 'invalid_asset')
  exactKeys(value, ['asset_id', 'sha256', 'byte_size', 'mime_type', 'pixel_width', 'pixel_height'], '图片元数据字段无效', 'invalid_asset')
  const assetId = uuid(value.asset_id, '图片身份无效', 'invalid_asset')
  assertHash(value.sha256, '图片摘要格式无效')
  if (typeof value.mime_type !== 'string' || !MIME_TYPES.has(value.mime_type as InboxMimeType)) throw validationError('invalid_asset', '只支持 JPEG、PNG 和 WebP 图片')
  const byteSize = positiveInteger(value.byte_size, '图片大小无效', 'invalid_asset')
  const width = positiveInteger(value.pixel_width, '图片宽度无效', 'invalid_asset')
  const height = positiveInteger(value.pixel_height, '图片高度无效', 'invalid_asset')
  if (byteSize > INBOX_MAX_IMAGE_BYTES) throw validationError('limit_exceeded', '单张图片超过10 MiB')
  if (width * height > INBOX_MAX_PIXELS) throw validationError('limit_exceeded', '图片超过25,000,000像素')
  return { asset_id: assetId, sha256: value.sha256 as string, byte_size: byteSize, mime_type: value.mime_type as InboxMimeType, pixel_width: width, pixel_height: height }
}

export function assertBase64ForImage(encoded: string, image: InboxImageMeta): Uint8Array {
  if (!encoded || encoded.length % 4 !== 0 || !/^(?:[A-Za-z0-9+/]{4})*(?:[A-Za-z0-9+/]{2}==|[A-Za-z0-9+/]{3}=)?$/.test(encoded)) {
    throw validationError('invalid_asset', '图片传输编码无效')
  }
  let binary: string
  try { binary = atob(encoded) }
  catch { throw validationError('invalid_asset', '图片传输编码无效') }
  const bytes = Uint8Array.from(binary, character => character.charCodeAt(0))
  if (bytes.byteLength !== image.byte_size || inboxBytesSha256(bytes) !== image.sha256 || bytesToBase64(bytes) !== encoded) {
    throw validationError('invalid_hash', '图片字节与已保存草稿摘要不匹配')
  }
  return bytes
}

export function bytesToBase64(bytes: Uint8Array): string {
  let binary = ''
  const blockSize = 0x8000
  for (let offset = 0; offset < bytes.length; offset += blockSize) {
    binary += String.fromCharCode(...bytes.subarray(offset, Math.min(offset + blockSize, bytes.length)))
  }
  return btoa(binary)
}

export function base64ToBytes(encoded: string): Uint8Array {
  let binary: string
  try { binary = atob(encoded) }
  catch { throw validationError('invalid_asset', '本机图片编码无效') }
  return Uint8Array.from(binary, character => character.charCodeAt(0))
}

export function sniffImageMime(bytes: Uint8Array): InboxMimeType | null {
  if (bytes.length >= 3 && bytes[0] === 0xff && bytes[1] === 0xd8 && bytes[2] === 0xff) return 'image/jpeg'
  if (bytes.length >= 8 && bytes[0] === 0x89 && bytes[1] === 0x50 && bytes[2] === 0x4e && bytes[3] === 0x47 && bytes[4] === 0x0d && bytes[5] === 0x0a && bytes[6] === 0x1a && bytes[7] === 0x0a) return 'image/png'
  if (bytes.length >= 12 && ascii(bytes, 0, 4) === 'RIFF' && ascii(bytes, 8, 4) === 'WEBP') return 'image/webp'
  return null
}

export function sameImages(left: readonly InboxImageMeta[], right: readonly InboxImageMeta[]): boolean {
  return left.length === right.length && left.every((item, index) => {
    const other = right[index]
    return !!other && item.asset_id === other.asset_id && item.sha256 === other.sha256 && item.byte_size === other.byte_size &&
      item.mime_type === other.mime_type && item.pixel_width === other.pixel_width && item.pixel_height === other.pixel_height
  })
}

export function isInboxNotFound(error: unknown): boolean {
  if (!error || typeof error !== 'object') return false
  const value = error as { code?: unknown; message?: unknown }
  return value.code === 'OS-PLUG-FILE-0008' || (typeof value.message === 'string' && /not found|does not exist|no such file/i.test(value.message))
}

function assertKnowledgeMeta(input: unknown): SubmissionManifest['knowledge'] {
  const value = object(input, '知识提交元数据无效', 'invalid_submission')
  exactKeys(value, ['city_hint', 'source_url', 'user_note'], '知识提交元数据字段无效', 'invalid_submission')
  const cityHint = optionalText(value.city_hint, 100, '城市提示无效', 'invalid_submission')
  const userNote = optionalText(value.user_note, 2000, '个人备注无效', 'invalid_submission')
  let sourceUrl: string | null
  if (value.source_url === null) sourceUrl = null
  else if (typeof value.source_url === 'string' && value.source_url.length <= 2048) {
    try {
      const parsed = new URL(value.source_url)
      if (!['http:', 'https:'].includes(parsed.protocol) || parsed.username || parsed.password) throw new Error()
      sourceUrl = value.source_url
    } catch { throw validationError('invalid_submission', '来源链接必须是无凭据的HTTP或HTTPS地址') }
  } else throw validationError('invalid_submission', '来源链接无效')
  return { city_hint: cityHint, source_url: sourceUrl, user_note: userNote }
}

function assertHotelMeta(input: unknown): NonNullable<SubmissionManifest['hotel']> {
  const value = object(input, '酒店提交元数据无效', 'invalid_submission')
  exactKeys(value, ['session_id', 'trip_id', 'trip_version_id', 'plan_hash', 'area_id', 'context_hash', 'source_platform', 'captured_at'], '酒店提交元数据字段无效', 'invalid_submission')
  if (!['ctrip', 'meituan', 'fliggy'].includes(String(value.source_platform))) throw validationError('invalid_submission', '酒店来源平台无效')
  return {
    session_id: uuid(value.session_id, '酒店流程身份无效', 'invalid_submission'),
    trip_id: uuid(value.trip_id, '行程身份无效', 'invalid_submission'),
    trip_version_id: uuid(value.trip_version_id, '行程版本身份无效', 'invalid_submission'),
    plan_hash: hash(value.plan_hash, '行程摘要无效'),
    area_id: uuid(value.area_id, '住宿区域身份无效', 'invalid_submission'),
    context_hash: hash(value.context_hash, '酒店上下文摘要无效'),
    source_platform: value.source_platform as NonNullable<SubmissionManifest['hotel']>['source_platform'],
    captured_at: timestamp(value.captured_at, '截图时间必须包含时区', 'invalid_submission')
  }
}

function assertHotelTarget(input: unknown): InboxOptions['hotel_targets'][number] {
  const value = object(input, '酒店目标格式无效', 'invalid_options')
  exactKeys(value, ['session_id', 'trip_id', 'trip_version_id', 'plan_hash', 'area_id', 'context_hash', 'city', 'area_name', 'strategy_label'], '酒店目标字段无效', 'invalid_options')
  if (typeof value.city !== 'string' || !value.city || codePointLength(value.city) > 100 ||
      typeof value.area_name !== 'string' || !value.area_name || codePointLength(value.area_name) > 200 ||
      typeof value.strategy_label !== 'string' || codePointLength(value.strategy_label) > 100) {
    throw validationError('invalid_options', '酒店目标展示信息无效')
  }
  return {
    session_id: uuid(value.session_id, '酒店流程身份无效', 'invalid_options'),
    trip_id: uuid(value.trip_id, '行程身份无效', 'invalid_options'),
    trip_version_id: uuid(value.trip_version_id, '行程版本身份无效', 'invalid_options'),
    plan_hash: hash(value.plan_hash, '行程摘要无效'),
    area_id: uuid(value.area_id, '住宿区域身份无效', 'invalid_options'),
    context_hash: hash(value.context_hash, '酒店上下文摘要无效'),
    city: value.city,
    area_name: value.area_name,
    strategy_label: value.strategy_label
  }
}

function assertLimits(input: unknown, kind: 'knowledge' | 'hotel'): InboxImageLimits {
  const value = object(input, '电脑图片限制无效', 'invalid_options')
  exactKeys(value, ['max_count', 'max_bytes', 'max_pixels', 'max_total_bytes'], '电脑图片限制字段无效', 'invalid_options')
  const limits = {
    max_count: positiveInteger(value.max_count, '图片数量限制无效', 'invalid_options'),
    max_bytes: positiveInteger(value.max_bytes, '单图大小限制无效', 'invalid_options'),
    max_pixels: positiveInteger(value.max_pixels, '像素限制无效', 'invalid_options'),
    max_total_bytes: positiveInteger(value.max_total_bytes, '图片总量限制无效', 'invalid_options')
  }
  const maxCount = kind === 'hotel' ? INBOX_MAX_HOTEL_IMAGES : INBOX_MAX_IMAGES
  if (limits.max_count > maxCount || limits.max_bytes > INBOX_MAX_IMAGE_BYTES || limits.max_pixels > INBOX_MAX_PIXELS || limits.max_total_bytes > INBOX_MAX_TOTAL_BYTES) {
    throw validationError('invalid_options', '电脑图片限制不能放宽本机安全上限')
  }
  return limits
}

function exactKeys(value: Record<string, unknown>, keys: string[], message: string, code: InboxValidationCode): void {
  const expected = new Set(keys)
  if (Object.keys(value).some(key => !expected.has(key)) || keys.some(key => !(key in value))) throw validationError(code, message)
}

function object(input: unknown, message: string, code: InboxValidationCode): Record<string, unknown> {
  if (!input || typeof input !== 'object' || Array.isArray(input)) throw validationError(code, message)
  return input as Record<string, unknown>
}

function uuid(input: unknown, message: string, code: InboxValidationCode): string {
  const value = normalizeInboxUuid(input)
  if (!value) throw validationError(code, message)
  return value
}

function hash(input: unknown, message: string): string {
  if (typeof input !== 'string' || !SHA256_PATTERN.test(input)) throw validationError('invalid_hash', message)
  return input
}

function assertHash(input: unknown, message: string): void { hash(input, message) }

function timestamp(input: unknown, message: string, code: InboxValidationCode = 'invalid_draft'): string {
  if (typeof input !== 'string' || !ISO_TIMESTAMP_PATTERN.test(input) || !Number.isFinite(Date.parse(input))) throw validationError(code, message)
  return input
}

function optionalText(input: unknown, maxCharacters: number, message: string, code: InboxValidationCode): string | null {
  if (input === null) return null
  if (typeof input !== 'string' || codePointLength(input) > maxCharacters) throw validationError(code, message)
  return input || null
}

function positiveInteger(input: unknown, message: string, code: InboxValidationCode = 'invalid_draft'): number {
  if (typeof input !== 'number' || !Number.isSafeInteger(input) || input < 1) throw validationError(code, message)
  return input
}

function codePointLength(value: string): number { return Array.from(value).length }
function ascii(bytes: Uint8Array, offset: number, length: number): string { return String.fromCharCode(...bytes.subarray(offset, offset + length)) }
function validationError(code: InboxValidationCode, message: string): InboxValidationError { return new InboxValidationError(code, message) }
