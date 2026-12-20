import {
  assertDraft,
  assertInboxDraftStatus,
  assertInboxOptions,
  assertInboxReceipt,
  assertSubmissionManifest,
  bytesToBase64,
  inboxBytesSha256,
  inboxPayloadSha256,
  isInboxUuid,
  sniffImageMime,
  INBOX_MAX_IMAGES,
  INBOX_MAX_HOTEL_IMAGES,
  INBOX_MAX_IMAGE_BYTES,
  INBOX_MAX_PIXELS,
  INBOX_MAX_TOTAL_BYTES
} from './inbox-validation'
import { withConnectedInbox } from './connection'
import { MobileApiError } from './http'
import { createInboxStore, InboxStoreError } from './inbox-store'
import type { InboxServiceErrorCode, InboxServicePublic } from './inbox-service-types'
import type {
  CreateImageDraftInput,
  CreateTextDraftInput,
  Draft,
  DraftView,
  InboxConnectionContext,
  InboxDraftScanResult,
  InboxOptions,
  InboxReceipt,
  InboxSubmissionRequest,
  SubmissionManifest,
  SubmissionSelection,
  StoredInboxReceiptRecord,
  StoredInboxSubmissionOutcomeRecord,
  StoredSubmissionRecord
} from './inbox-types'

export type { InboxServiceErrorCode } from './inbox-service-types'

export class InboxServiceError extends Error {
  constructor(
    readonly code: InboxServiceErrorCode,
    message: string,
    readonly view?: DraftView
  ) {
    super(message)
    this.name = 'InboxServiceError'
  }
}

export interface InboxServiceDependencies {
  store?: ReturnType<typeof createInboxStore>
  withConnectedInbox?: <T>(work: (context: InboxConnectionContext) => Promise<T>) => Promise<T>
}

const SAFE_UNCONFIRMED_MESSAGE = '电脑提交结果暂未确认；原图仍保留，联网后可安全检查或重试。'
const SAFE_STALE_MESSAGE = '电脑已确认这次酒店提交未接收；原图仍保留，请重新选择当前酒店目标。'
const SAFE_REJECTED_MESSAGE = '电脑明确拒收了这次提交；原稿仍保留，可重试相同提交或删除本机副本。'
const MAX_RAW_SUBMISSION_BYTES = 24 * 1024 * 1024

export function createInboxService(dependencies: InboxServiceDependencies = {}): InboxServicePublic {
  const store = dependencies.store ?? createInboxStore()
  const withInbox = dependencies.withConnectedInbox ?? withConnectedInbox

  async function viewAfterReadback(draftId: string): Promise<DraftView> {
    let scan: InboxDraftScanResult
    try { scan = await store.listDrafts() }
    catch (error) { throw toServiceError(error) }
    const view = scan.drafts.find(candidate => candidate.draft.draft_id === draftId)
    if (view) return view
    if (scan.invalid_count > 0) throw new InboxServiceError('draft_read_only', '本机收件箱含不可读取资料，未将其当作空列表。')
    throw new InboxServiceError('draft_not_found', '找不到这份本机草稿。')
  }

  async function safeReadView(draftId: string): Promise<DraftView | null> {
    try { return await viewAfterReadback(draftId) }
    catch { return null }
  }

  async function requireDraft(draftId: string): Promise<{ view: DraftView; draft: Draft }> {
    if (!isInboxUuid(draftId)) throw new InboxServiceError('draft_not_found', '本机草稿身份无效。')
    let record
    try { record = await store.readDraft(draftId) }
    catch (error) { throw toServiceError(error) }
    if (!record) throw new InboxServiceError('draft_not_found', '找不到这份本机草稿。')
    const view = await viewAfterReadback(draftId)
    try { return { view, draft: assertDraft(JSON.parse(record.wire.payload_json), draftId) } }
    catch (error) { throw toServiceError(error) }
  }

  async function createTextDraft(input: CreateTextDraftInput): Promise<DraftView> {
    const draft: Draft = {
      schema_version: 1,
      draft_id: newUuid(),
      created_at: new Date().toISOString(),
      purpose_hint: input.purpose_hint ?? 'undecided',
      input_type: 'text',
      text: input.text,
      city_hint: input.city_hint ?? null,
      images: []
    }
    try {
      const checked = assertDraft(draft)
      await store.createDraft(checked, new Map())
      return await viewAfterReadback(checked.draft_id)
    } catch (error) { throw toServiceError(error) }
  }

  async function createImageDraft(input: CreateImageDraftInput): Promise<DraftView> {
    const files = input.files
    if (!Array.isArray(files) || files.length < 1 || files.length > 4) throw new InboxServiceError('invalid_selection', '请选择1–4张图片。')
    let totalBytes = 0
    for (const file of files) {
      if (!(file instanceof Blob) || !Number.isSafeInteger(file.size) || file.size < 1 || file.size > INBOX_MAX_IMAGE_BYTES) {
        throw new InboxServiceError('invalid_selection', '图片为空或单张超过10 MiB，未保存草稿。')
      }
      totalBytes += file.size
      if (totalBytes > INBOX_MAX_TOTAL_BYTES) throw new InboxServiceError('invalid_selection', '图片原字节总量超过16 MiB，未保存草稿。')
    }

    const draftId = newUuid()
    const createdAt = new Date().toISOString()
    const images: Draft['images'] = []
    const assets = new Map<string, Blob>()
    for (const file of files) {
      let bytes: Uint8Array | null = null
      let bitmap: ImageBitmap | null = null
      try {
        bytes = new Uint8Array(await file.arrayBuffer())
        if (bytes.byteLength !== file.size) throw new InboxServiceError('invalid_selection', '读取图片时大小发生变化，请重新选择。')
        const mimeType = sniffImageMime(bytes)
        if (!mimeType || (file.type && file.type.toLowerCase() !== mimeType)) {
          throw new InboxServiceError('invalid_selection', '图片实际格式与文件类型不匹配；仅支持JPEG、PNG和WebP。')
        }
        bitmap = await createImageBitmap(file)
        const width = bitmap.width
        const height = bitmap.height
        if (!Number.isSafeInteger(width) || !Number.isSafeInteger(height) || width < 1 || height < 1 || width * height > INBOX_MAX_PIXELS) {
          throw new InboxServiceError('invalid_selection', '图片像素数超过25,000,000或尺寸无效。')
        }
        const meta: Draft['images'][number] = {
          asset_id: newUuid(),
          sha256: inboxBytesSha256(bytes),
          byte_size: bytes.byteLength,
          mime_type: mimeType,
          pixel_width: width,
          pixel_height: height
        }
        images.push(meta)
        // File is a Blob reference; only the adapters persist it. No temporary picker URI is retained.
        assets.set(meta.asset_id, file)
      } catch (error) {
        if (error instanceof InboxServiceError) throw error
        throw new InboxServiceError('invalid_selection', '图片无法读取或解码；未创建本机草稿。')
      } finally {
        bitmap?.close()
        bytes?.fill(0)
      }
    }

    const draft: Draft = {
      schema_version: 1,
      draft_id: draftId,
      created_at: createdAt,
      purpose_hint: input.purpose_hint ?? 'undecided',
      input_type: 'images',
      text: null,
      city_hint: input.city_hint ?? null,
      images
    }
    try {
      const checked = assertDraft(draft)
      await store.createDraft(checked, assets)
      return await viewAfterReadback(checked.draft_id)
    } catch (error) { throw toServiceError(error) }
    finally { assets.clear() }
  }

  async function listDrafts(): Promise<InboxDraftScanResult> {
    try { return await store.listDrafts() }
    catch (error) { throw toServiceError(error) }
  }

  async function readDraft(draftId: string): Promise<DraftView> {
    return (await requireDraft(draftId)).view
  }

  async function readDraftImage(draftId: string, assetId: string): Promise<Blob> {
    const { draft } = await requireDraft(draftId)
    if (!draft.images.some(image => image.asset_id === assetId)) throw new InboxServiceError('draft_not_found', '找不到这张本机图片。')
    try { return await store.readDraftImage(draftId, assetId) }
    catch (error) { throw toServiceError(error) }
  }

  async function deleteDraft(draftId: string): Promise<void> {
    const { view } = await requireDraft(draftId)
    if (view.read_only) throw new InboxServiceError('draft_read_only', '本机草稿存在无法确认的记录，未删除原图。', view)
    if (view.delivery === 'unconfirmed' && view.submission_outcome !== 'context_stale' && view.submission_outcome !== 'rejected') {
      throw new InboxServiceError('submission_unconfirmed', '提交是否送达尚未确认，先检查电脑回执再删除。', view)
    }
    const now = new Date().toISOString()
    try {
      await store.deleteDraft({ storage_schema_version: 1, saved_at: now, draft_id: draftId, deleted_at: now })
      const deleted = await store.readDraft(draftId)
      if (deleted) throw new InboxServiceError('storage_failed', '本机删除标记已写入，但草稿仍可读；未报告删除完成。')
    } catch (error) { throw toServiceError(error) }
  }

  async function loadInboxOptions(): Promise<InboxOptions> {
    try {
      return await withInbox(async connection => {
        const options = assertInboxOptions(await connection.getOptions())
        if (options.server_id !== connection.server_id) throw new InboxServiceError('server_mismatch', '电脑身份已变化，未更改本机草稿。')
        if (!connection.isSessionCurrent()) throw new InboxServiceError('connection_changed', '电脑连接已变化，未应用迟到结果。')
        return options
      })
    } catch (error) { throw toServiceError(error) }
  }

  async function submitDraft(draftId: string, selection: SubmissionSelection): Promise<DraftView> {
    const { view: initialView, draft } = await requireDraft(draftId)
    if (initialView.read_only) throw new InboxServiceError('draft_read_only', '本机草稿存在未知或损坏记录，已暂停提交。', initialView)
    if (initialView.receipt) return initialView

    try {
      return await withInbox(async connection => {
        if (!connection.isSessionCurrent()) throw new InboxServiceError('connection_changed', '电脑连接已变化，未开始提交。')
        const currentSubmission = await store.readSubmission(draftId)
        if (currentSubmission && currentSubmission.server_id !== connection.server_id) {
          throw new InboxServiceError('server_mismatch', '这份草稿已绑定另一台电脑，不会转投。', initialView)
        }

        let submission = currentSubmission
        let previousReceipt: InboxReceipt | null = null
        if (currentSubmission) {
          try {
            previousReceipt = assertInboxReceipt(await connection.getReceipt(draftId), {
              draftId,
              serverId: currentSubmission.server_id,
              manifestSha256: currentSubmission.manifest_sha256,
              purpose: manifestFromRecord(currentSubmission, draft).purpose
            })
          } catch (error) {
            if (!isReceiptNotFound(error)) return withWarning(await viewAfterReadback(draftId), SAFE_UNCONFIRMED_MESSAGE)
          }
          if (previousReceipt) {
            await persistReceipt(store, previousReceipt)
            return await viewAfterReadback(draftId)
          }
        }

        let manifest: SubmissionManifest
        if (currentSubmission) {
          const outcome = await store.readSubmissionOutcome(draftId, currentSubmission.server_id, currentSubmission.manifest_sha256)
          if (outcome?.resolution !== 'context_stale' || outcome.sequence !== currentSubmission.sequence) {
            // Unknown delivery is still bound to the persisted intent. Ignore fresh UI selections
            // and retry the exact stored manifest, even if today's hotel targets have changed.
            submission = currentSubmission
            manifest = manifestFromRecord(currentSubmission, draft)
          } else {
            const options = assertInboxOptions(await connection.getOptions())
            if (options.server_id !== connection.server_id) throw new InboxServiceError('server_mismatch', '电脑身份已变化，未更改本机草稿。')
            const proposed = buildManifest(draft, selection, options, connection.server_id)
            const proposedJson = JSON.stringify(proposed)
            const proposedHash = inboxPayloadSha256(proposedJson)
            if (currentSubmission.manifest_sha256 === proposedHash && currentSubmission.manifest_json === proposedJson) {
              return withWarning(await viewAfterReadback(draftId), SAFE_STALE_MESSAGE)
            }
            submission = await store.saveSubmission(makeSubmissionRecord(proposedJson, proposedHash, currentSubmission.sequence + 1, connection.server_id))
            manifest = proposed
          }
        } else {
          const options = assertInboxOptions(await connection.getOptions())
          if (options.server_id !== connection.server_id) throw new InboxServiceError('server_mismatch', '电脑身份已变化，未更改本机草稿。')
          manifest = buildManifest(draft, selection, options, connection.server_id)
          const manifestJson = JSON.stringify(manifest)
          const manifestHash = inboxPayloadSha256(manifestJson)
          submission = await store.saveSubmission(makeSubmissionRecord(manifestJson, manifestHash, 1, connection.server_id))
        }
        if (!submission) throw new InboxServiceError('storage_failed', '固定提交意图未能保存，未发送资料。')

        const request = await makeSubmissionRequest(store, draft, submission)
        let receipt: InboxReceipt
        try {
          receipt = assertInboxReceipt(await connection.submitDraft(draftId, request), {
            draftId,
            serverId: connection.server_id,
            manifestSha256: submission.manifest_sha256,
            purpose: manifest.purpose
          })
        } catch (error) {
          if (isContextStale(error)) {
            let recovered: InboxReceipt | null
            try { recovered = await tryReadReceipt(connection, draftId, submission) }
            catch { return withWarning(await viewAfterReadback(draftId), SAFE_UNCONFIRMED_MESSAGE) }
            if (recovered) {
              await persistReceipt(store, recovered)
              return await viewAfterReadback(draftId)
            }
            const staleRecord: StoredInboxSubmissionOutcomeRecord = {
              storage_schema_version: 1,
              saved_at: new Date().toISOString(),
              sequence: submission.sequence,
              draft_id: draftId,
              server_id: submission.server_id,
              manifest_sha256: submission.manifest_sha256,
              resolution: 'context_stale'
            }
            await store.saveSubmissionOutcome(staleRecord)
            return withWarning(await viewAfterReadback(draftId), SAFE_STALE_MESSAGE)
          }
          if (isExplicitInboxRejection(error)) {
            let recovered: InboxReceipt | null
            try { recovered = await tryReadReceipt(connection, draftId, submission) }
            catch { return withWarning(await viewAfterReadback(draftId), SAFE_UNCONFIRMED_MESSAGE) }
            if (recovered) {
              await persistReceipt(store, recovered)
              return await viewAfterReadback(draftId)
            }
            const rejectedRecord: StoredInboxSubmissionOutcomeRecord = {
              storage_schema_version: 1,
              saved_at: new Date().toISOString(),
              sequence: submission.sequence,
              draft_id: draftId,
              server_id: submission.server_id,
              manifest_sha256: submission.manifest_sha256,
              resolution: 'rejected'
            }
            await store.saveSubmissionOutcome(rejectedRecord)
            return withWarning(await viewAfterReadback(draftId), SAFE_REJECTED_MESSAGE)
          }
          let recovered: InboxReceipt | null = null
          try { recovered = await tryReadReceipt(connection, draftId, submission) }
          catch { /* The saved submission remains unconfirmed when receipt lookup is unreachable. */ }
          if (recovered) {
            await persistReceipt(store, recovered)
            return await viewAfterReadback(draftId)
          }
          return withWarning(await viewAfterReadback(draftId), SAFE_UNCONFIRMED_MESSAGE)
        }
        await persistReceipt(store, receipt)
        return await viewAfterReadback(draftId)
      })
    } catch (error) {
      if (error instanceof InboxServiceError) throw error
      const view = await safeReadView(draftId)
      if (view && view.delivery === 'unconfirmed') return withWarning(view, SAFE_UNCONFIRMED_MESSAGE)
      throw toServiceError(error, view ?? initialView)
    }
  }

  async function refreshDraftStatus(draftId: string): Promise<DraftView> {
    const { view: initialView } = await requireDraft(draftId)
    if (initialView.read_only) throw new InboxServiceError('draft_read_only', '本机草稿状态含未知或损坏记录，已暂停刷新。', initialView)
    try {
      return await withInbox(async connection => {
        const storedSubmission = await store.readSubmission(draftId)
        let receipt = initialView.receipt
        if (!receipt && storedSubmission) {
          try {
            receipt = assertInboxReceipt(await connection.getReceipt(draftId), {
              draftId,
              serverId: storedSubmission.server_id,
              manifestSha256: storedSubmission.manifest_sha256,
              purpose: manifestFromRecord(storedSubmission, initialView.draft).purpose
            })
            await persistReceipt(store, receipt)
          } catch (error) {
            if (isReceiptNotFound(error)) return withWarning(await viewAfterReadback(draftId), SAFE_UNCONFIRMED_MESSAGE)
            return withWarning(await viewAfterReadback(draftId), SAFE_UNCONFIRMED_MESSAGE)
          }
        }
        if (!receipt) return initialView
        const status = assertInboxDraftStatus(await connection.getStatus(draftId), receipt)
        await store.saveStatus({ storage_schema_version: 1, saved_at: new Date().toISOString(), status })
        return await viewAfterReadback(draftId)
      })
    } catch (error) {
      const view = await safeReadView(draftId)
      if (view) return withWarning(view, view.receipt ? '电脑状态暂时无法刷新；显示上次查看结果。' : SAFE_UNCONFIRMED_MESSAGE)
      throw toServiceError(error, initialView)
    }
  }

  return {
    createTextDraft,
    createImageDraft,
    listDrafts,
    readDraft,
    readDraftImage,
    deleteDraft,
    loadInboxOptions,
    submitDraft,
    refreshDraftStatus
  }
}

export const inboxService = createInboxService()

export const createTextDraft = (input: CreateTextDraftInput): Promise<DraftView> => inboxService.createTextDraft(input)
export const createImageDraft = (input: CreateImageDraftInput): Promise<DraftView> => inboxService.createImageDraft(input)
export const listDrafts = (): Promise<InboxDraftScanResult> => inboxService.listDrafts()
export const readDraft = (draftId: string): Promise<DraftView> => inboxService.readDraft(draftId)
export const readDraftImage = (draftId: string, assetId: string): Promise<Blob> => inboxService.readDraftImage(draftId, assetId)
export const deleteDraft = (draftId: string): Promise<void> => inboxService.deleteDraft(draftId)
export const loadInboxOptions = (): Promise<InboxOptions> => inboxService.loadInboxOptions()
export const submitDraft = (draftId: string, selection: SubmissionSelection): Promise<DraftView> => inboxService.submitDraft(draftId, selection)
export const refreshDraftStatus = (draftId: string): Promise<DraftView> => inboxService.refreshDraftStatus(draftId)

function buildManifest(draft: Draft, selection: SubmissionSelection, options: InboxOptions, serverId: string): SubmissionManifest {
  if (selection.purpose === 'knowledge_text') {
    if (draft.input_type !== 'text') throw new InboxServiceError('invalid_selection', '文字草稿只能作为知识资料提交。')
    return assertSubmissionManifest({
      schema_version: 1,
      draft_id: draft.draft_id,
      server_id: serverId,
      purpose: selection.purpose,
      created_at: draft.created_at,
      text: draft.text,
      images: [],
      knowledge: selection.knowledge,
      hotel: null
    }, { draft, serverId })
  }
  if (selection.purpose === 'knowledge_images') {
    if (draft.input_type !== 'images') throw new InboxServiceError('invalid_selection', '这份草稿不能作为知识截图提交。')
    enforceImageLimits(draft, options.knowledge_limits, options.knowledge_images_enabled, false)
    return assertSubmissionManifest({
      schema_version: 1,
      draft_id: draft.draft_id,
      server_id: serverId,
      purpose: selection.purpose,
      created_at: draft.created_at,
      text: null,
      images: draft.images,
      knowledge: selection.knowledge,
      hotel: null
    }, { draft, serverId })
  }
  if (selection.purpose !== 'hotel_list') throw new InboxServiceError('invalid_selection', '提交用途无效。')
  const hotelSelection = selection.hotel
  if (draft.input_type !== 'images') throw new InboxServiceError('invalid_selection', '这份草稿不能作为酒店截图提交。')
  if (!options.hotel_targets.some(target => sameHotelTarget(target, hotelSelection))) {
    throw new InboxServiceError('invalid_selection', '酒店目标已变化，请重新读取电脑上的目标列表。')
  }
  enforceImageLimits(draft, options.hotel_limits, options.hotel_images_enabled, true)
  return assertSubmissionManifest({
    schema_version: 1,
    draft_id: draft.draft_id,
    server_id: serverId,
    purpose: selection.purpose,
    created_at: draft.created_at,
    text: null,
    images: draft.images,
    knowledge: null,
    hotel: hotelSelection
  }, { draft, serverId })
}

function enforceImageLimits(draft: Draft, limits: InboxOptions['knowledge_limits'], enabled: boolean, hotel: boolean): void {
  if (!enabled) throw new InboxServiceError('options_unavailable', hotel ? '电脑尚未启用酒店截图接收。' : '电脑尚未启用知识图片接收。')
  const maxCount = Math.min(limits.max_count, hotel ? INBOX_MAX_HOTEL_IMAGES : INBOX_MAX_IMAGES)
  const maxBytes = Math.min(limits.max_bytes, INBOX_MAX_IMAGE_BYTES)
  const maxPixels = Math.min(limits.max_pixels, INBOX_MAX_PIXELS)
  const maxTotalBytes = Math.min(limits.max_total_bytes, INBOX_MAX_TOTAL_BYTES)
  const totalBytes = draft.images.reduce((sum, image) => sum + image.byte_size, 0)
  if (draft.images.length > maxCount || totalBytes > maxTotalBytes || draft.images.some(image => image.byte_size > maxBytes || image.pixel_width * image.pixel_height > maxPixels)) {
    throw new InboxServiceError('invalid_selection', '图片不符合电脑当前的数量、单图大小、像素或总量限制；原草稿仍保留。')
  }
}

function sameHotelTarget(
  target: InboxOptions['hotel_targets'][number],
  selection: NonNullable<Extract<SubmissionSelection, { purpose: 'hotel_list' }>['hotel']>
): boolean {
  return target.session_id === selection.session_id && target.trip_id === selection.trip_id &&
    target.trip_version_id === selection.trip_version_id && target.plan_hash === selection.plan_hash &&
    target.area_id === selection.area_id && target.context_hash === selection.context_hash
}

function makeSubmissionRecord(
  manifestJson: string,
  manifestSha256: string,
  sequence: number,
  serverId: string
): StoredSubmissionRecord {
  return { storage_schema_version: 1, saved_at: new Date().toISOString(), sequence, server_id: serverId, manifest_json: manifestJson, manifest_sha256: manifestSha256 }
}

function manifestFromRecord(record: StoredSubmissionRecord, draft: Draft): SubmissionManifest {
  let parsed: unknown
  try { parsed = JSON.parse(record.manifest_json) as unknown }
  catch { throw new InboxServiceError('draft_read_only', '本机固定提交意图无法解析；原图仍保留。') }
  try { return assertSubmissionManifest(parsed, { draft, serverId: record.server_id }) }
  catch { throw new InboxServiceError('draft_read_only', '本机固定提交意图与原草稿不匹配；原图仍保留。') }
}

async function makeSubmissionRequest(
  store: ReturnType<typeof createInboxStore>,
  draft: Draft,
  submission: StoredSubmissionRecord
): Promise<InboxSubmissionRequest> {
  let manifest: SubmissionManifest
  try { manifest = assertSubmissionManifest(JSON.parse(submission.manifest_json) as unknown, { draft, serverId: submission.server_id }) }
  catch { throw new InboxServiceError('draft_read_only', '提交意图原文与草稿不匹配，已暂停上传。') }
  const images: InboxSubmissionRequest['images'] = []
  for (const meta of manifest.images) {
    let bytes: Uint8Array | null = null
    try {
      bytes = await store.readDraftImageBytes(draft.draft_id, meta.asset_id)
      if (bytes.byteLength !== meta.byte_size || inboxBytesSha256(bytes) !== meta.sha256 || sniffImageMime(bytes) !== meta.mime_type) {
        throw new InboxServiceError('draft_read_only', '本机原图摘要或格式不匹配，已暂停提交。')
      }
      const dataBase64 = bytesToBase64(bytes)
      if (dataBase64.length !== Math.ceil(meta.byte_size / 3) * 4) throw new InboxServiceError('draft_read_only', '本机原图传输编码长度不匹配，已暂停上传。')
      images.push({ asset_id: meta.asset_id, data_base64: dataBase64 })
    } catch (error) {
      if (error instanceof InboxServiceError) throw error
      throw toServiceError(error)
    } finally { bytes?.fill(0) }
  }
  if (inboxPayloadSha256(submission.manifest_json) !== submission.manifest_sha256) {
    throw new InboxServiceError('draft_read_only', '提交意图原文或摘要发生变化，已暂停上传。')
  }
  const request: InboxSubmissionRequest = {
    schema_version: 1,
    manifest_json: submission.manifest_json,
    manifest_sha256: submission.manifest_sha256,
    images
  }
  const serialized = JSON.stringify(request)
  if (new TextEncoder().encode(serialized).byteLength > MAX_RAW_SUBMISSION_BYTES) {
    throw new InboxServiceError('invalid_selection', '图片请求超过24 MiB传输上限；原图仍保留。')
  }
  return request
}

async function persistReceipt(store: ReturnType<typeof createInboxStore>, receipt: InboxReceipt): Promise<void> {
  const record: StoredInboxReceiptRecord = { storage_schema_version: 1, saved_at: new Date().toISOString(), receipt }
  await store.saveReceipt(record)
  const readBack = await store.readReceipt(receipt.draft_id, receipt.server_id)
  if (!readBack || !sameReceipt(readBack.receipt, receipt)) throw new InboxServiceError('storage_failed', '电脑已回应，但本机无法读回真实回执；请保留原稿。')
}

async function tryReadReceipt(connection: InboxConnectionContext, draftId: string, submission: StoredSubmissionRecord): Promise<InboxReceipt | null> {
  try {
    const manifest = JSON.parse(submission.manifest_json) as SubmissionManifest
    return assertInboxReceipt(await connection.getReceipt(draftId), {
      draftId,
      serverId: submission.server_id,
      manifestSha256: submission.manifest_sha256,
      purpose: manifest.purpose
    })
  } catch (error) {
    if (isReceiptNotFound(error)) return null
    throw error
  }
}

function isReceiptNotFound(error: unknown): boolean {
  return error instanceof MobileApiError && error.status === 404 && error.code === 'mobile_inbox_not_found'
}

function isContextStale(error: unknown): boolean {
  return error instanceof MobileApiError && error.status === 409 && error.code === 'mobile_inbox_context_stale'
}

function isExplicitInboxRejection(error: unknown): boolean {
  return error instanceof MobileApiError && (
    (error.status === 400 && error.code === 'mobile_inbox_invalid') ||
    (error.status === 413 && error.code === 'mobile_inbox_too_large') ||
    (error.status === 503 && error.code === 'mobile_inbox_disabled')
  )
}

function sameReceipt(left: InboxReceipt, right: InboxReceipt): boolean {
  return left.receipt_id === right.receipt_id && left.server_id === right.server_id && left.draft_id === right.draft_id &&
    left.manifest_sha256 === right.manifest_sha256 && left.purpose === right.purpose && left.target_kind === right.target_kind &&
    left.target_id === right.target_id && left.initial_job_id === right.initial_job_id && left.received_at === right.received_at && left.status === right.status
}

function withWarning(view: DraftView, warning: string): DraftView { return { ...view, warning } }

function toServiceError(error: unknown, view?: DraftView): InboxServiceError {
  if (error instanceof InboxServiceError) return error
  if (error instanceof InboxStoreError) {
    const messages: Record<string, string> = {
      storage_unavailable: '本机收件箱暂时不可用；原草稿仍保留。',
      storage_write_failed: '本机未能保存资料；原有草稿仍保留。',
      storage_readback_failed: '本机写入后读回校验失败；未报告保存成功。',
      draft_conflict: '本机已有不同内容的同一草稿，原资料未覆盖。',
      draft_not_found: '找不到这份本机草稿。',
      draft_read_only: '本机草稿存在未知或损坏记录，已暂停修改。',
      asset_invalid: '本机原图缺失或摘要不匹配；草稿仍保留。',
      quota_exceeded: error.message,
      submission_conflict: error.message,
      receipt_conflict: '电脑回执与本机固定提交意图不匹配；原图仍保留。',
      status_invalid: '电脑状态无法与本机回执匹配；原回执仍保留。'
    }
    return new InboxServiceError(error.code === 'draft_not_found' ? 'draft_not_found' : error.code === 'draft_read_only' ? 'draft_read_only' : 'storage_failed', messages[error.code] ?? '本机收件箱操作失败；原资料仍保留。', view)
  }
  if (error instanceof MobileApiError) {
    if (error.code === 'mobile_reauth_required' || error.code === 'mobile_session_invalid') return new InboxServiceError('not_connected', '请先连接已记住的电脑；本机草稿仍可离线查看。', view)
    if (error.code === 'mobile_operation_in_progress') return new InboxServiceError('operation_in_progress', '另一项连接操作仍在进行，请稍后重试。', view)
    if (error.code === 'mobile_inbox_context_stale') return new InboxServiceError('context_stale', SAFE_STALE_MESSAGE, view)
    if (error.code === 'mobile_server_mismatch') return new InboxServiceError('server_mismatch', '当前连接不是保存该草稿的电脑，不会转投。', view)
    return new InboxServiceError('network_unavailable', error.message || '电脑暂时不可达；本机草稿仍保留。', view)
  }
  if (error instanceof Error && error.name === 'InboxValidationError') return new InboxServiceError('invalid_selection', error.message, view)
  return new InboxServiceError('storage_failed', '本机收件箱操作未能确认；原资料仍保留。', view)
}

function newUuid(): string {
  if (typeof globalThis.crypto?.randomUUID === 'function') return globalThis.crypto.randomUUID().toLowerCase()
  const bytes = new Uint8Array(16)
  globalThis.crypto.getRandomValues(bytes)
  bytes[6] = (bytes[6]! & 0x0f) | 0x40
  bytes[8] = (bytes[8]! & 0x3f) | 0x80
  const hex = [...bytes].map(byte => byte.toString(16).padStart(2, '0')).join('')
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`
}
