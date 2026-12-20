import { mobilePlatform } from './platform'
import { createSnapshotStore } from './snapshot-store'
import { createNotebookStore } from './notebook-store'
import { createInboxStore } from './inbox-store'
import { assertBase64ForImage, assertStoredDraftRecord, bytesToBase64, normalizeInboxUuid } from './inbox-validation'
import type { InboxPortableRecords } from './inbox-types'
import { InboxStoreError as InboxStoreErrorClass } from './inbox-store'
import { InboxValidationError } from './inbox-validation'
import { NotebookStoreError } from './notebook-store'
import { SnapshotStoreError } from './snapshot-store'
import {
  BackupValidationError,
  assertPersonalBackupPayload,
  createBackupExportBudget,
  createPersonalBackupEnvelope,
  inboxDeletionRestoreTargetKey,
  inboxDraftRestoreTargetKey,
  inboxOutcomeRestoreTargetKey,
  inboxReceiptRestoreTargetKey,
  inboxStatusRestoreTargetKey,
  inboxSubmissionRestoreTargetKey,
  notebookReceiptRestoreTargetKey,
  notebookRevisionRestoreTargetKey,
  parsePersonalBackupBytes,
  personalBackupFileSha256,
  snapshotRestoreTargetKey
} from './backup-validation'
import { BackupStoreError, personalBackupStore } from './backup-store'
import type {
  PersonalBackupEnvelope,
  PersonalBackupExportResult,
  PersonalBackupImportPreview,
  PersonalBackupImportReceipt,
  PersonalBackupPayload,
  PersonalBackupPreview,
  PersonalBackupRestoreResult,
  PersonalBackupService,
  PersonalBackupServiceState,
  PendingPersonalBackupImport,
  PersonalBackupStore
} from './backup-types'

export type PersonalBackupServiceErrorCode =
  | 'backup_file_too_large'
  | 'backup_images_too_large'
  | 'backup_record_limit'
  | 'backup_invalid'
  | 'backup_unsupported'
  | 'backup_conflict'
  | 'backup_pending'
  | 'backup_storage'

export class PersonalBackupServiceError extends Error {
  constructor(readonly code: PersonalBackupServiceErrorCode, message: string) {
    super(message)
    this.name = 'PersonalBackupServiceError'
  }
}

const MAX_BACKUP_FILE_BYTES = 64 * 1024 * 1024
let serviceBusy = false
const ownedExportFiles = new Set<string>()

const snapshotStore = createSnapshotStore()
const notebookStore = createNotebookStore()
const inboxStore = createInboxStore()

export const personalBackupService: PersonalBackupService = {
  async createBackup(): Promise<PersonalBackupExportResult> {
    if (serviceBusy) throw serviceError('backup_pending', '恢复正在进行，请完成或取消后再导出。')
    const pendingRead = await readPendingSafe()
    if (pendingRead.pending || pendingRead.recovery_required) throw serviceError('backup_pending', '当前有未完成恢复，请先继续恢复或在开始写入前取消。')
    serviceBusy = true
    let allBytes: Uint8Array | null = null
    let fileName: string | null = null
    try {
      const payload = await collectLocalPayload()
      const backupId = createBackupUuid()
      const createdAt = new Date().toISOString()
      const encoded = createPersonalBackupEnvelope(payload, backupId, createdAt)
      allBytes = encoded.bytes
      fileName = `${backupId}.json`
      const fileSha256 = personalBackupFileSha256(allBytes)
      let browserBlob: Blob | null = null
      if (mobilePlatform.isNative()) {
        ownedExportFiles.add(fileName)
        const readBack = await personalBackupStore.writeExportCache(fileName, allBytes, fileSha256)
        if (readBack.byteLength !== allBytes.byteLength || personalBackupFileSha256(readBack) !== fileSha256) {
          readBack.fill(0)
          throw serviceError('backup_storage', '备份临时文件读回校验失败；本机资料未修改。')
        }
        readBack.fill(0)
      } else {
        const copy = allBytes.slice()
        browserBlob = new Blob([copy.buffer as ArrayBuffer], { type: 'application/json;charset=utf-8' })
        copy.fill(0)
      }
      return {
        ...encoded.preview,
        file_name: fileName,
        byte_size: allBytes.byteLength,
        file_sha256: fileSha256,
        browser_blob: browserBlob
      }
    } catch (error) {
      if (fileName && ownedExportFiles.has(fileName)) {
        try { await personalBackupStore.cleanupExport(fileName) } catch { /* Keep the original export failure visible. */ }
        ownedExportFiles.delete(fileName)
      }
      throw toServiceError(error)
    } finally {
      allBytes?.fill(0)
      serviceBusy = false
    }
  },

  async cleanupExport(fileName: string): Promise<void> {
    if (!/^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.json$/.test(fileName) || !ownedExportFiles.has(fileName)) {
      throw serviceError('backup_invalid', '只能清理本次导出的临时备份文件。')
    }
    try {
      await personalBackupStore.cleanupExport(fileName)
      ownedExportFiles.delete(fileName)
    } catch (error) { throw toServiceError(error) }
  },

  async inspectImport(file: File): Promise<PersonalBackupImportPreview> {
    const { bytes, envelope, payload, preview } = await readAndValidateFile(file)
    try {
      await validateImageDimensions(payload)
      const targetState = await classifyTarget(envelope, payload)
      return { ...preview, target_state: targetState }
    } catch (error) { throw toServiceError(error) }
    finally { bytes.fill(0) }
  },

  async restoreImport(file: File, expected): Promise<PersonalBackupRestoreResult> {
    if (serviceBusy) throw serviceError('backup_pending', '恢复正在进行，请等待当前步骤结束。')
    serviceBusy = true
    let bytes: Uint8Array | null = null
    try {
      const parsed = await readAndValidateFile(file)
      bytes = parsed.bytes
      if (parsed.envelope.backup_id !== expected.backup_id || parsed.envelope.payload_sha256 !== expected.payload_sha256) {
        throw serviceError('backup_conflict', '确认后的备份文件已变化，请重新预览。')
      }
      await validateImageDimensions(parsed.payload)
      const pendingRead = await readPendingSafe()
      if (pendingRead.pending) {
        let pending = pendingRead.pending
        if (pending.backup_id !== parsed.envelope.backup_id || pending.payload_sha256 !== parsed.envelope.payload_sha256) {
          throw serviceError('backup_pending', '另一份备份正在恢复；请继续该恢复后再处理此文件。')
        }
        const pendingReceipt = await personalBackupStore.readReceipt(parsed.envelope.backup_id)
        if (pendingReceipt) {
          if (pendingReceipt.payload_sha256 !== parsed.envelope.payload_sha256) throw serviceError('backup_conflict', '该备份身份已有不同内容的成功回执。')
          await personalBackupStore.completeImport(pendingReceipt)
          return { state: 'restored', preview: { ...parsed.preview, target_state: 'identical' }, receipt: pendingReceipt }
        }
        pending = await refreshStage(pending, parsed.envelope, bytes)
        return await runRestore(parsed.envelope, parsed.payload, { ...parsed.preview, target_state: 'has_pending' }, pending)
      }

      const priorReceipt = await personalBackupStore.readReceipt(parsed.envelope.backup_id)
      if (priorReceipt) {
        if (priorReceipt.payload_sha256 !== parsed.envelope.payload_sha256) throw serviceError('backup_conflict', '该备份身份已有不同内容的成功回执。')
        return { state: 'restored', preview: { ...parsed.preview, target_state: 'identical' }, receipt: priorReceipt }
      }

      const targetState = await classifyTarget(parsed.envelope, parsed.payload)
      if (targetState === 'nonempty_conflict' || targetState === 'has_pending') {
        throw serviceError('backup_conflict', '目标设备已有不同资料；为保护现有内容，本次恢复未开始。')
      }
      const fileSha256 = personalBackupFileSha256(bytes)
      const stagedFileName = `${parsed.envelope.backup_id}-${fileSha256}.json`
      await personalBackupStore.stageImport({
        backup_id: parsed.envelope.backup_id,
        payload_sha256: parsed.envelope.payload_sha256,
        file_sha256: fileSha256,
        file_size: bytes.byteLength,
        bytes
      })
      const stagedReadBack = await personalBackupStore.readStagedImport({ file_name: stagedFileName, file_sha256: fileSha256, file_size: bytes.byteLength })
      if (stagedReadBack.byteLength !== bytes.byteLength || personalBackupFileSha256(stagedReadBack) !== fileSha256) {
        stagedReadBack.fill(0)
        throw serviceError('backup_storage', '备份暂存读回校验失败；本机既有资料未修改。')
      }
      stagedReadBack.fill(0)
      const now = new Date().toISOString()
      const pending = await personalBackupStore.beginPending(newPending(parsed.preview, fileSha256, bytes.byteLength, now))
      if (targetState === 'identical') {
        await personalBackupStore.appendPending({ ...pending, phase: 'verify', updated_at: new Date().toISOString() })
        const receipt = createImportReceipt(parsed.envelope)
        await personalBackupStore.completeImport(receipt)
        return { state: 'restored', preview: { ...parsed.preview, target_state: 'identical' }, receipt }
      }
      return await runRestore(parsed.envelope, parsed.payload, { ...parsed.preview, target_state: targetState }, pending)
    } catch (error) { throw toServiceError(error) }
    finally { bytes?.fill(0); serviceBusy = false }
  },

  async getState(): Promise<PersonalBackupServiceState> {
    const state = await readPendingSafe()
    return { pending: state.pending, restoring: serviceBusy, recovery_required: state.recovery_required }
  },

  async resumeImport(file?: File): Promise<PersonalBackupRestoreResult> {
    if (serviceBusy) throw serviceError('backup_pending', '恢复正在进行，请等待当前步骤结束。')
    serviceBusy = true
    let bytes: Uint8Array | null = null
    try {
      let state = await readPendingSafe()
      if (!state.pending) throw serviceError('backup_pending', state.recovery_required ? '恢复状态需要重新选择原备份文件。' : '当前没有可继续的恢复。')
      let pending = state.pending
      let envelope: PersonalBackupEnvelope
      let payload: PersonalBackupPayload
      let preview: PersonalBackupPreview
      try {
        bytes = await personalBackupStore.readStagedImport({
          file_name: pending.staged_file_name,
          file_sha256: pending.file_sha256,
          file_size: pending.file_size
        })
        const parsed = parsePersonalBackupBytes(bytes)
        envelope = parsed.envelope
        payload = parsed.payload
        preview = parsed.preview
      } catch (stagedError) {
        bytes?.fill(0)
        bytes = null
        if (!file) throw toServiceError(stagedError)
        const selected = await readAndValidateFile(file)
        bytes = selected.bytes
        envelope = selected.envelope
        payload = selected.payload
        preview = selected.preview
        if (envelope.backup_id !== pending.backup_id || envelope.payload_sha256 !== pending.payload_sha256) {
          throw serviceError('backup_pending', '所选文件不是当前待恢复备份，未继续写入。')
        }
        await validateImageDimensions(payload)
        const fileSha = personalBackupFileSha256(bytes)
        await personalBackupStore.stageImport({ backup_id: pending.backup_id, payload_sha256: pending.payload_sha256, file_sha256: fileSha, file_size: bytes.byteLength, bytes })
        pending = await personalBackupStore.appendPending({
          ...pending,
          file_sha256: fileSha,
          file_size: bytes.byteLength,
          staged_file_name: `${pending.backup_id}-${fileSha}.json`,
          updated_at: new Date().toISOString()
        })
      }
      if (envelope.backup_id !== pending.backup_id || envelope.payload_sha256 !== pending.payload_sha256) {
        throw serviceError('backup_pending', '暂存文件与待恢复备份不匹配；现有资料保持不变。')
      }
      await validateImageDimensions(payload)
      const completedReceipt = await personalBackupStore.readReceipt(envelope.backup_id)
      if (completedReceipt) {
        if (completedReceipt.payload_sha256 !== envelope.payload_sha256) throw serviceError('backup_conflict', '该备份身份已有不同内容的成功回执。')
        await personalBackupStore.completeImport(completedReceipt)
        return { state: 'restored', preview: { ...preview, target_state: 'identical' }, receipt: completedReceipt }
      }
      state = await readPendingSafe()
      if (!state.pending || state.pending.backup_id !== pending.backup_id || state.pending.payload_sha256 !== pending.payload_sha256) {
        throw serviceError('backup_pending', '待恢复状态发生变化；现有资料保持不变。')
      }
      return await runRestore(envelope, payload, { ...preview, target_state: 'has_pending' }, state.pending)
    } catch (error) { throw toServiceError(error) }
    finally { bytes?.fill(0); serviceBusy = false }
  },

  async cancelImport(): Promise<void> {
    const state = await readPendingSafe()
    const pending = state.pending
    if (!pending) return
    if (pending.current_target !== null || !pendingHasZeroProgress(pending)) {
      throw serviceError('backup_pending', '恢复已经开始写入；只能继续恢复，不会删除任何已有资料。')
    }
    try {
      await personalBackupStore.cancelPending({ backup_id: pending.backup_id, payload_sha256: pending.payload_sha256 })
    } catch (error) { throw toServiceError(error) }
  }
}

async function collectLocalPayload(): Promise<PersonalBackupPayload> {
  const budget = createBackupExportBudget()
  const snapshots = await snapshotStore.exportAll(budget)
  const notebooks = await notebookStore.exportAll(budget)
  const inboxData: InboxPortableRecords = await inboxStore.exportAll(budget)
  const drafts = new Map<string, ReturnType<typeof assertStoredDraftRecord>['draft']>()
  for (const record of inboxData.drafts) {
    const checked = assertStoredDraftRecord(record)
    drafts.set(checked.draft.draft_id, checked.draft)
  }
  const assets: PersonalBackupPayload['inbox']['assets'] = []
  for (const asset of inboxData.assets) {
    const draft = drafts.get(asset.draft_id)
    const meta = draft?.images.find(image => image.asset_id === asset.asset_id)
    if (!meta) {
      asset.bytes.fill(0)
      throw serviceError('backup_invalid', '收件箱图片没有对应草稿清单，整份备份已拒绝。')
    }
    await assertImageDimensions(meta, asset.bytes)
    assets.push({ draft_id: asset.draft_id, asset_id: asset.asset_id, data_base64: bytesToBase64(asset.bytes) })
    asset.bytes.fill(0)
  }
  return assertPersonalBackupPayload({
    schema_version: 1,
    snapshots,
    notebooks,
    inbox: {
      drafts: inboxData.drafts,
      assets,
      submissions: inboxData.submissions,
      outcomes: inboxData.outcomes,
      receipts: inboxData.receipts,
      statuses: inboxData.statuses,
      deletions: inboxData.deletions
    }
  })
}

async function readAndValidateFile(file: File): Promise<{ bytes: Uint8Array; envelope: PersonalBackupEnvelope; payload: PersonalBackupPayload; preview: PersonalBackupPreview }> {
  if (!file || typeof file.size !== 'number' || file.size < 1) throw serviceError('backup_invalid', '请选择有效的个人备份文件。')
  if (file.size > MAX_BACKUP_FILE_BYTES) throw serviceError('backup_file_too_large', '备份文件超过64 MiB上限；没有读取或写入设备资料。')
  let bytes: Uint8Array
  try { bytes = new Uint8Array(await file.arrayBuffer()) }
  catch { throw serviceError('backup_storage', '无法读取所选备份文件；本机资料未修改。') }
  if (bytes.byteLength !== file.size) { bytes.fill(0); throw serviceError('backup_invalid', '备份文件读取不完整；本机资料未修改。') }
  try { return { bytes, ...parsePersonalBackupBytes(bytes) } }
  catch (error) { bytes.fill(0); throw toServiceError(error) }
}

async function validateImageDimensions(payload: PersonalBackupPayload): Promise<void> {
  const drafts = new Map(payload.inbox.drafts.map(record => {
    const draft = assertStoredDraftRecord(record).draft
    return [draft.draft_id, draft] as const
  }))
  for (const asset of payload.inbox.assets) {
    const draft = drafts.get(asset.draft_id)
    const meta = draft?.images.find(image => image.asset_id === asset.asset_id)
    if (!meta) throw serviceError('backup_invalid', '图片与草稿元数据不匹配。')
    const bytes = assertBase64ForImage(asset.data_base64, meta)
    try { await assertImageDimensions(meta, bytes) }
    finally { bytes.fill(0) }
  }
}

async function assertImageDimensions(meta: { pixel_width: number; pixel_height: number; mime_type: string }, bytes: Uint8Array): Promise<void> {
  if (typeof createImageBitmap !== 'function') throw serviceError('backup_invalid', '当前设备无法安全验证图片尺寸；没有写入任何内容。')
  let bitmap: ImageBitmap
  try { bitmap = await createImageBitmap(new Blob([bytes.slice().buffer as ArrayBuffer], { type: meta.mime_type })) }
  catch { throw serviceError('backup_invalid', '备份图片无法解码；整份文件已拒绝。') }
  try {
    if (bitmap.width !== meta.pixel_width || bitmap.height !== meta.pixel_height || bitmap.width * bitmap.height > 25_000_000) {
      throw serviceError('backup_invalid', '备份图片实际尺寸与清单不一致；整份文件已拒绝。')
    }
  } finally { bitmap.close() }
}

async function classifyTarget(envelope: PersonalBackupEnvelope, payload: PersonalBackupPayload): Promise<PersonalBackupImportPreview['target_state']> {
  const pendingRead = await readPendingSafe()
  if (pendingRead.pending || (pendingRead.recovery_required && !pendingRead.rebuild_initial_allowed)) return 'has_pending'
  const receipt = await personalBackupStore.readReceipt(envelope.backup_id)
  if (receipt) {
    if (receipt.payload_sha256 !== envelope.payload_sha256) throw serviceError('backup_conflict', '该备份身份已有不同内容的成功回执。')
    return 'identical'
  }
  const current = await collectLocalPayload()
  if (payloadEmpty(current)) return 'empty'
  return samePayload(current, payload) ? 'identical' : 'nonempty_conflict'
}

async function runRestore(
  envelope: PersonalBackupEnvelope,
  payload: PersonalBackupPayload,
  preview: PersonalBackupImportPreview,
  initialPending: PendingPersonalBackupImport
): Promise<PersonalBackupRestoreResult> {
  const result = { ...preview, target_state: 'has_pending' as const }
  let pending = initialPending
  payload = stablePayload(payload)
  const snapshots = [...payload.snapshots]
  const revisions = [...payload.notebooks.revisions]
  const notebookReceipts = [...payload.notebooks.receipts]
  const drafts = [...payload.inbox.drafts]
  const submissions = [...payload.inbox.submissions]
  const outcomes = [...payload.inbox.outcomes]
  const inboxReceipts = [...payload.inbox.receipts]
  const statuses = [...payload.inbox.statuses]
  const deletions = [...payload.inbox.deletions]

  async function setPhase(phase: PendingPersonalBackupImport['phase']): Promise<void> {
    if (pending.phase === phase) return
    if (pending.current_target !== null) throw serviceError('backup_pending', '上一次目标写入尚待确认，请继续同一恢复。')
    pending = await personalBackupStore.appendPending({ ...pending, phase, updated_at: new Date().toISOString() })
  }

  async function applyTarget(
    targetKey: string,
    phase: PendingPersonalBackupImport['phase'],
    update: (current: PendingPersonalBackupImport) => PendingPersonalBackupImport,
    action: (permit: Awaited<ReturnType<PersonalBackupStore['createPermit']>>) => Promise<unknown>
  ): Promise<void> {
    if (pending.current_target && pending.current_target !== targetKey) throw serviceError('backup_pending', '待恢复目标与持久计划不匹配；未覆盖任何资料。')
    await setPhase(phase)
    const permit = await personalBackupStore.createPermit({ backup_id: pending.backup_id, payload_sha256: pending.payload_sha256, target_key: targetKey })
    await action(permit)
    const updated = update({ ...pending, current_target: null, updated_at: new Date().toISOString() })
    pending = await personalBackupStore.clearCurrentTarget(updated)
  }

  try {
    for (let index = pending.snapshot_index; index < snapshots.length; index += 1) {
      const record = snapshots[index]!
      const key = snapshotRestoreTargetKey(record)
      await applyTarget(key, 'snapshots', current => ({ ...current, snapshot_index: index + 1 }), permit => snapshotStore.restoreRecord(record, permit))
    }
    for (let index = pending.notebook_revision_index; index < revisions.length; index += 1) {
      const record = revisions[index]!
      const key = notebookRevisionRestoreTargetKey(record)
      await applyTarget(key, 'notebooks', current => ({ ...current, notebook_revision_index: index + 1 }), permit => notebookStore.restoreRevision(record, permit))
    }
    for (let index = pending.notebook_receipt_index; index < notebookReceipts.length; index += 1) {
      const record = notebookReceipts[index]!
      const key = notebookReceiptRestoreTargetKey(record)
      await applyTarget(key, 'notebooks', current => ({ ...current, notebook_receipt_index: index + 1 }), permit => notebookStore.restoreReceipt(record, permit))
    }
    const draftModels = new Map(drafts.map(record => {
      const draft = assertStoredDraftRecord(record).draft
      return [draft.draft_id, draft] as const
    }))
    for (let index = pending.inbox_draft_index; index < drafts.length; index += 1) {
      const record = drafts[index]!
      const draft = draftModels.get(requireInboxIdFromRecord(record))!
      const images = new Map<string, Uint8Array>()
      for (const meta of draft.images) {
        const asset = payload.inbox.assets.find(item => item.draft_id === draft.draft_id && item.asset_id === meta.asset_id)
        if (!asset) throw serviceError('backup_invalid', '待恢复草稿缺少原图。')
        images.set(meta.asset_id, assertBase64ForImage(asset.data_base64, meta))
      }
      const key = inboxDraftRestoreTargetKey(draft.draft_id)
      try {
        await applyTarget(key, 'inbox', current => ({ ...current, inbox_draft_index: index + 1, inbox_asset_index: current.inbox_asset_index + draft.images.length }), permit => inboxStore.restoreDraft(record, images, permit))
      } finally { for (const bytes of images.values()) bytes.fill(0) }
    }
    for (let index = pending.inbox_submission_index; index < submissions.length; index += 1) {
      const record = submissions[index]!
      const key = inboxSubmissionRestoreTargetKey(record)
      await applyTarget(key, 'inbox', current => ({ ...current, inbox_submission_index: index + 1 }), permit => inboxStore.restoreSubmission(record, permit))
    }
    for (let index = pending.inbox_outcome_index; index < outcomes.length; index += 1) {
      const record = outcomes[index]!
      const key = inboxOutcomeRestoreTargetKey(record)
      await applyTarget(key, 'inbox', current => ({ ...current, inbox_outcome_index: index + 1 }), permit => inboxStore.restoreOutcome(record, permit))
    }
    for (let index = pending.inbox_receipt_index; index < inboxReceipts.length; index += 1) {
      const record = inboxReceipts[index]!
      const key = inboxReceiptRestoreTargetKey(record)
      await applyTarget(key, 'inbox', current => ({ ...current, inbox_receipt_index: index + 1 }), permit => inboxStore.restoreReceipt(record, permit))
    }
    for (let index = pending.inbox_status_index; index < statuses.length; index += 1) {
      const record = statuses[index]!
      const key = inboxStatusRestoreTargetKey(record)
      await applyTarget(key, 'inbox', current => ({ ...current, inbox_status_index: index + 1 }), permit => inboxStore.restoreStatus(record, permit))
    }
    for (let index = pending.inbox_deletion_index; index < deletions.length; index += 1) {
      const record = deletions[index]!
      const key = inboxDeletionRestoreTargetKey(record)
      await applyTarget(key, 'inbox', current => ({ ...current, inbox_deletion_index: index + 1 }), permit => inboxStore.restoreDeletion(record, permit))
    }
    pending = await personalBackupStore.appendPending({ ...pending, phase: 'verify', current_target: null, updated_at: new Date().toISOString() })
    const restored = await collectLocalPayload()
    if (!samePayload(restored, payload)) throw serviceError('backup_conflict', '恢复读回内容与完整备份不一致；请继续恢复，原资料不会被清理。')
    const receipt = createImportReceipt(envelope)
    await personalBackupStore.completeImport(receipt)
    return { state: 'restored', preview: result, receipt }
  } catch (error) { throw toServiceError(error) }
}

function newPending(preview: PersonalBackupPreview, fileSha: string, fileSize: number, now: string): PendingPersonalBackupImport {
  return {
    schema_version: 1,
    backup_id: preview.backup_id,
    payload_sha256: preview.payload_sha256,
    file_sha256: fileSha,
    file_size: fileSize,
    staged_file_name: `${preview.backup_id}-${fileSha}.json`,
    phase: 'staged',
    current_target: null,
    snapshot_index: 0,
    notebook_revision_index: 0,
    notebook_receipt_index: 0,
    inbox_draft_index: 0,
    inbox_asset_index: 0,
    inbox_submission_index: 0,
    inbox_outcome_index: 0,
    inbox_receipt_index: 0,
    inbox_status_index: 0,
    inbox_deletion_index: 0,
    created_at: now,
    updated_at: now
  }
}

async function refreshStage(pending: PendingPersonalBackupImport, envelope: PersonalBackupEnvelope, bytes: Uint8Array): Promise<PendingPersonalBackupImport> {
  const fileSha = personalBackupFileSha256(bytes)
  if (pending.file_sha256 === fileSha && pending.file_size === bytes.byteLength) {
    try {
      const staged = await personalBackupStore.readStagedImport({ file_name: pending.staged_file_name, file_sha256: pending.file_sha256, file_size: pending.file_size })
      const valid = staged.byteLength === bytes.byteLength && personalBackupFileSha256(staged) === fileSha
      staged.fill(0)
      if (valid) return pending
    } catch { /* Re-selecting the same package repairs only this package's private stage. */ }
  }
  await personalBackupStore.stageImport({ backup_id: envelope.backup_id, payload_sha256: envelope.payload_sha256, file_sha256: fileSha, file_size: bytes.byteLength, bytes })
  return personalBackupStore.appendPending({ ...pending, file_sha256: fileSha, file_size: bytes.byteLength, staged_file_name: `${envelope.backup_id}-${fileSha}.json`, updated_at: new Date().toISOString() })
}

async function readPendingSafe() {
  try { return await personalBackupStore.readPending() }
  catch (error) { throw toServiceError(error) }
}

function createImportReceipt(envelope: PersonalBackupEnvelope): PersonalBackupImportReceipt {
  return { schema_version: 1, backup_id: envelope.backup_id, payload_sha256: envelope.payload_sha256, restored_at: new Date().toISOString(), status: 'restored' }
}

function pendingHasZeroProgress(pending: PendingPersonalBackupImport): boolean {
  return pending.snapshot_index === 0 && pending.notebook_revision_index === 0 && pending.notebook_receipt_index === 0 &&
    pending.inbox_draft_index === 0 && pending.inbox_asset_index === 0 && pending.inbox_submission_index === 0 &&
    pending.inbox_outcome_index === 0 && pending.inbox_receipt_index === 0 && pending.inbox_status_index === 0 && pending.inbox_deletion_index === 0
}

function createBackupUuid(): string {
  const cryptoApi = globalThis.crypto
  if (cryptoApi && typeof cryptoApi.randomUUID === 'function') return cryptoApi.randomUUID().toLowerCase()
  if (!cryptoApi || typeof cryptoApi.getRandomValues !== 'function') throw serviceError('backup_storage', '当前设备没有可用的安全随机数来源。')
  const bytes = cryptoApi.getRandomValues(new Uint8Array(16))
  bytes[6] = (bytes[6]! & 0x0f) | 0x40
  bytes[8] = (bytes[8]! & 0x3f) | 0x80
  const hex = [...bytes].map(value => value.toString(16).padStart(2, '0')).join('')
  return `${hex.slice(0, 8)}-${hex.slice(8, 12)}-${hex.slice(12, 16)}-${hex.slice(16, 20)}-${hex.slice(20)}`
}

function payloadEmpty(payload: PersonalBackupPayload): boolean {
  return payload.snapshots.length === 0 && payload.notebooks.revisions.length === 0 && payload.notebooks.receipts.length === 0 &&
    payload.inbox.drafts.length === 0 && payload.inbox.assets.length === 0 && payload.inbox.submissions.length === 0 &&
    payload.inbox.outcomes.length === 0 && payload.inbox.receipts.length === 0 && payload.inbox.statuses.length === 0 && payload.inbox.deletions.length === 0
}

function samePayload(left: PersonalBackupPayload, right: PersonalBackupPayload): boolean {
  return JSON.stringify(stablePayload(left)) === JSON.stringify(stablePayload(right))
}

function stablePayload(payload: PersonalBackupPayload): PersonalBackupPayload {
  const sort = <T>(items: T[], key: (item: T) => string) => [...items].sort((a, b) => key(a).localeCompare(key(b)))
  const compareNotebookRevision = (left: PersonalBackupPayload['notebooks']['revisions'][number], right: PersonalBackupPayload['notebooks']['revisions'][number]) => {
    const a = JSON.parse(left.wire.payload_json) as { server_id: string; trip_id: string; notebook_id: string; revision: number }
    const b = JSON.parse(right.wire.payload_json) as { server_id: string; trip_id: string; notebook_id: string; revision: number }
    return `${a.server_id}/${a.trip_id}/${a.notebook_id}`.localeCompare(`${b.server_id}/${b.trip_id}/${b.notebook_id}`) || a.revision - b.revision
  }
  const compareNotebookReceipt = (left: PersonalBackupPayload['notebooks']['receipts'][number], right: PersonalBackupPayload['notebooks']['receipts'][number]) =>
    `${left.receipt.server_id}/${left.receipt.trip_id}/${left.receipt.notebook_id}`.localeCompare(`${right.receipt.server_id}/${right.receipt.trip_id}/${right.receipt.notebook_id}`) ||
    left.receipt.revision - right.receipt.revision
  const compareSubmission = (left: PersonalBackupPayload['inbox']['submissions'][number], right: PersonalBackupPayload['inbox']['submissions'][number]) => {
    const a = JSON.parse(left.manifest_json) as { draft_id: string }
    const b = JSON.parse(right.manifest_json) as { draft_id: string }
    return a.draft_id.localeCompare(b.draft_id) || left.sequence - right.sequence
  }
  const compareOutcome = (left: PersonalBackupPayload['inbox']['outcomes'][number], right: PersonalBackupPayload['inbox']['outcomes'][number]) =>
    left.draft_id.localeCompare(right.draft_id) || left.sequence - right.sequence || left.resolution.localeCompare(right.resolution)
  const compareStatus = (left: PersonalBackupPayload['inbox']['statuses'][number], right: PersonalBackupPayload['inbox']['statuses'][number]) =>
    `${left.status.receipt.draft_id}/${left.status.receipt.server_id}/${left.status.receipt.manifest_sha256}`.localeCompare(`${right.status.receipt.draft_id}/${right.status.receipt.server_id}/${right.status.receipt.manifest_sha256}`) ||
    Date.parse(left.status.checked_at) - Date.parse(right.status.checked_at) || left.saved_at.localeCompare(right.saved_at)
  return {
    schema_version: 1,
    snapshots: sort(payload.snapshots, snapshotRestoreTargetKey),
    notebooks: {
      revisions: [...payload.notebooks.revisions].sort(compareNotebookRevision),
      receipts: [...payload.notebooks.receipts].sort(compareNotebookReceipt)
    },
    inbox: {
      drafts: sort(payload.inbox.drafts, record => requireInboxIdFromRecord(record)),
      assets: sort(payload.inbox.assets, item => `${item.draft_id}/${item.asset_id}`),
      submissions: [...payload.inbox.submissions].sort(compareSubmission),
      outcomes: [...payload.inbox.outcomes].sort(compareOutcome),
      receipts: sort(payload.inbox.receipts, inboxReceiptRestoreTargetKey),
      statuses: [...payload.inbox.statuses].sort(compareStatus),
      deletions: sort(payload.inbox.deletions, inboxDeletionRestoreTargetKey)
    }
  }
}

function requireInboxIdFromRecord(record: PersonalBackupPayload['inbox']['drafts'][number]): string {
  const value = JSON.parse(record.wire.payload_json) as { draft_id?: unknown }
  const id = normalizeInboxUuid(value.draft_id)
  if (!id) throw serviceError('backup_invalid', '备份草稿身份无效。')
  return id
}

function errorMessage(code: PersonalBackupServiceErrorCode): string {
  switch (code) {
    case 'backup_file_too_large': return '备份文件超过64 MiB上限；未截取任何资料。'
    case 'backup_images_too_large': return '原图总量超过32 MiB上限；未缩图或遗漏图片。'
    case 'backup_record_limit': return '备份记录数量超过本机安全上限。'
    case 'backup_invalid': return '备份损坏、结构不完整或引用不匹配；整份文件已拒绝。'
    case 'backup_unsupported': return '备份包含当前版本不支持的数据；原有资料未修改。'
    case 'backup_conflict': return '目标已有不同内容；为保护现有资料，本次没有覆盖。'
    case 'backup_pending': return '存在未完成的恢复；请继续同一备份或在开始写入前取消。'
    case 'backup_storage': return '本机备份存储暂时不可用；已有有效资料保持不变。'
  }
}

function serviceError(code: PersonalBackupServiceErrorCode, message = errorMessage(code)): PersonalBackupServiceError {
  return new PersonalBackupServiceError(code, message)
}

function toServiceError(error: unknown): PersonalBackupServiceError {
  if (error instanceof PersonalBackupServiceError) return error
  if (error instanceof InboxValidationError) return error.code === 'unsupported_schema' ? serviceError('backup_unsupported') : serviceError('backup_invalid')
  if (error instanceof BackupValidationError) {
    if (error.code === 'file_too_large') return serviceError('backup_file_too_large')
    if (error.code === 'images_too_large') return serviceError('backup_images_too_large')
    if (error.code === 'record_limit') return serviceError('backup_record_limit')
    if (error.code === 'unsupported_schema') return serviceError('backup_unsupported')
    return serviceError('backup_invalid')
  }
  if (error instanceof SnapshotStoreError || error instanceof NotebookStoreError || error instanceof InboxStoreErrorClass) {
    if (/conflict|wrong_source|not_found/.test(error.code)) return serviceError('backup_conflict')
    if (/unsupported/.test(error.code)) return serviceError('backup_unsupported')
    if (/invalid|read_only|asset/.test(error.code)) return serviceError('backup_invalid')
    if (/storage|quota|write|readback/.test(error.code)) return serviceError('backup_storage')
  }
  if (error instanceof BackupStoreError) {
    if (error.code === 'backup_conflict') return serviceError('backup_conflict')
    if (error.code === 'backup_pending') return serviceError('backup_pending')
    if (error.code === 'backup_unsupported') return serviceError('backup_unsupported')
    if (error.code === 'backup_invalid') return serviceError('backup_invalid')
    return serviceError('backup_storage')
  }
  const code = error && typeof error === 'object' ? (error as { code?: unknown }).code : undefined
  if (code === 'file_too_large') return serviceError('backup_file_too_large')
  if (code === 'images_too_large') return serviceError('backup_images_too_large')
  if (code === 'record_limit') return serviceError('backup_record_limit')
  if (code === 'unsupported_schema') return serviceError('backup_unsupported')
  if (code === 'backup_conflict') return serviceError('backup_conflict')
  if (code === 'backup_pending') return serviceError('backup_pending')
  if (code === 'backup_invalid') return serviceError('backup_invalid')
  return serviceError('backup_storage')
}
