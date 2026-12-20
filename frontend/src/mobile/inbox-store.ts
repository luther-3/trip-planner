import { Directory, Encoding } from '@capacitor/filesystem'
import type { FilesystemPlugin } from '@capacitor/filesystem'
import { mobilePlatform } from './platform'
import type {
  Draft,
  DraftView,
  InboxDraftStatus,
  InboxDraftScanResult,
  InboxDeletionRecord,
  InboxReceipt,
  InboxStore,
  StoredDraftRecord,
  StoredInboxReceiptRecord,
  StoredInboxStatusRecord,
  StoredInboxSubmissionOutcomeRecord,
  StoredSubmissionRecord,
  SubmissionManifest
} from './inbox-types'
import type { InboxPortableRecords } from './inbox-types'
import type { BackupRestorePermit, PersonalBackupExportBudget } from './backup-types'
import {
  assertDraft,
  assertInboxDeletionRecord,
  assertInboxDraftStatus,
  assertInboxReceipt,
  assertSubmissionManifest,
  assertStoredInboxSubmissionOutcomeRecord,
  assertStoredDraftRecord,
  assertStoredInboxReceiptRecord,
  assertStoredInboxStatusRecord,
  assertStoredSubmissionRecord,
  base64ToBytes,
  bytesToBase64,
  createDraftWire,
  inboxBytesSha256,
  isInboxUuid,
  isInboxNotFound,
  normalizeInboxUuid,
  sniffImageMime
} from './inbox-validation'
import { InboxValidationError } from './inbox-validation'
import {
  BackupValidationError,
  assertNoDuplicateJsonKeys,
  chargeBackupRecord,
  createBackupExportBudget,
  inboxDeletionRestoreTargetKey,
  inboxDraftRestoreTargetKey,
  inboxOutcomeRestoreTargetKey,
  inboxReceiptRestoreTargetKey,
  inboxStatusRestoreTargetKey,
  inboxSubmissionRestoreTargetKey,
  preflightBackupImage,
  MAX_PERSONAL_BACKUP_FILE_BYTES
} from './backup-validation'

export const INBOX_DATABASE_NAME = 'trip-planner.mobile.inbox.v1'
export const INBOX_DRAFT_STORE = 'drafts'
export const INBOX_ASSET_STORE = 'assets'
export const INBOX_SUBMISSION_STORE = 'submissions'
export const INBOX_OUTCOME_STORE = 'outcomes'
export const INBOX_RECEIPT_STORE = 'receipts'
export const INBOX_STATUS_STORE = 'statuses'
export const INBOX_DELETION_STORE = 'deletions'
export const INBOX_DATABASE_VERSION = 1
export const INBOX_FILESYSTEM_ROOT = 'trip-planner/mobile-inbox/v1'
const MAX_DRAFT_RECORD_BYTES = 2 * 1024 * 1024
const MAX_AUXILIARY_RECORD_BYTES = 2 * 1024 * 1024

export type InboxStoreErrorCode =
  | 'storage_unavailable'
  | 'storage_write_failed'
  | 'storage_readback_failed'
  | 'draft_conflict'
  | 'draft_not_found'
  | 'draft_read_only'
  | 'asset_invalid'
  | 'quota_exceeded'
  | 'submission_conflict'
  | 'receipt_conflict'
  | 'status_invalid'

export class InboxStoreError extends Error {
  constructor(readonly code: InboxStoreErrorCode, message: string) {
    super(message)
    this.name = 'InboxStoreError'
  }
}

interface RawStoredAsset {
  storage_schema_version: 1
  draft_id: string
  asset_id: string
  sha256: string
  byte_size: number
  mime_type: string
  data: Blob
}

interface RawRow {
  key: string
  value: unknown
}

export function createInboxStore(): InboxStore {
  if (mobilePlatform.isNative()) return createFilesystemInboxStore(mobilePlatform.filesystem)
  return createIndexedDbInboxStore()
}

export function createFilesystemInboxStore(
  filesystem: FilesystemPlugin,
  options: { directory?: Directory; root?: string } = {}
): InboxStore {
  const directory = options.directory ?? Directory.Data
  const root = options.root ?? INBOX_FILESYSTEM_ROOT

  async function ensureDirectory(path: string): Promise<void> {
    try {
      const entry = await filesystem.stat({ path, directory })
      if (entry.type !== 'directory') throw storageUnavailable()
    } catch (error) {
      if (!isInboxNotFound(error)) throw storageUnavailable()
      try { await filesystem.mkdir({ path, directory, recursive: true }) }
      catch { throw storageUnavailable() }
    }
  }

  async function readUtf8(path: string, maxBytes = MAX_AUXILIARY_RECORD_BYTES): Promise<unknown> {
    let stat: Awaited<ReturnType<FilesystemPlugin['stat']>>
    try { stat = await filesystem.stat({ path, directory }) }
    catch (error) { if (isInboxNotFound(error)) throw error; throw storageUnavailable() }
    if (stat.type !== 'file' || !Number.isSafeInteger(stat.size) || stat.size < 0 || stat.size > maxBytes) {
      throw new InboxStoreError('draft_read_only', '本机收件箱记录大小或类型无效，已保留原文件。')
    }
    try {
      const result = await filesystem.readFile({ path, directory, encoding: Encoding.UTF8 })
      if (typeof result.data !== 'string') throw new Error()
      return JSON.parse(result.data) as unknown
    } catch (error) {
      if (error instanceof InboxStoreError) throw error
      throw new InboxStoreError('draft_read_only', '本机收件箱记录无法解析，已保留原文件。')
    }
  }

  /** M4-only target read that distinguishes malformed JSON from files we must preserve. */
  async function readRestoreTargetText(path: string, maxBytes = MAX_AUXILIARY_RECORD_BYTES): Promise<string | null> {
    let stat: Awaited<ReturnType<FilesystemPlugin['stat']>>
    try { stat = await filesystem.stat({ path, directory }) }
    catch (error) { if (isInboxNotFound(error)) return null; throw storageUnavailable() }
    if (stat.type !== 'file' || !Number.isSafeInteger(stat.size) || stat.size < 0 || stat.size > maxBytes) {
      throw new InboxStoreError('draft_read_only', '恢复目标文件大小或类型无法确认，已保留原文件。')
    }
    let result: Awaited<ReturnType<FilesystemPlugin['readFile']>>
    try { result = await filesystem.readFile({ path, directory, encoding: Encoding.UTF8 }) }
    catch { throw storageUnavailable() }
    if (typeof result.data !== 'string') throw new InboxStoreError('draft_read_only', '恢复目标不是有效文本，已保留原文件。')
    return result.data
  }

  async function readStrictJsonForExport(path: string, maxBytes = MAX_AUXILIARY_RECORD_BYTES): Promise<unknown> {
    const text = await readRestoreTargetText(path, maxBytes)
    if (text === null) throw new InboxStoreError('draft_read_only', '完整备份枚举期间记录消失，无法安全导出。')
    assertNoDuplicateJsonKeys(text)
    try { return JSON.parse(text) as unknown }
    catch { throw new InboxStoreError('draft_read_only', '本机收件箱记录无法解析，无法安全导出完整备份。') }
  }

  async function readDraftRecord(path: string, draftId: string): Promise<StoredDraftRecord> {
    try { return assertStoredDraftRecord(await readUtf8(path, MAX_DRAFT_RECORD_BYTES), draftId).record }
    catch (error) { throw mapRecordError(error, '本机草稿不可读取，已保留原文件。') }
  }

  async function draftPayload(path: string, draftId: string): Promise<Draft> {
    try { return assertStoredDraftRecord(await readUtf8(path, MAX_DRAFT_RECORD_BYTES), draftId).draft }
    catch (error) { throw mapRecordError(error, '本机草稿不可读取，已保留原文件。') }
  }

  async function fileExists(path: string): Promise<boolean> {
    try { await filesystem.stat({ path, directory }); return true }
    catch (error) { if (isInboxNotFound(error)) return false; throw storageUnavailable() }
  }

  async function readAssetBytes(draft: Draft, assetId: string): Promise<Uint8Array> {
    const meta = draft.images.find(image => image.asset_id === assetId)
    if (!meta) throw new InboxStoreError('draft_not_found', '找不到这张本机图片。')
    const path = nativeAssetPath(root, draft.draft_id, meta.asset_id, meta.sha256)
    let stat: Awaited<ReturnType<FilesystemPlugin['stat']>>
    try { stat = await filesystem.stat({ path, directory }) }
    catch (error) { if (isInboxNotFound(error)) throw new InboxStoreError('asset_invalid', '本机原图缺失，草稿仍保留。'); throw storageUnavailable() }
    if (stat.type !== 'file' || stat.size !== meta.byte_size) throw new InboxStoreError('asset_invalid', '本机原图大小与草稿清单不符，草稿仍保留。')
    try {
      const result = await filesystem.readFile({ path, directory })
      if (typeof result.data !== 'string') throw new Error()
      const bytes = base64ToBytes(result.data)
      assertAssetBytes(meta, bytes)
      return bytes
    } catch (error) {
      if (error instanceof InboxStoreError) throw error
      throw new InboxStoreError('asset_invalid', '本机原图摘要或格式不匹配，草稿仍保留。')
    }
  }

  async function inspectAssets(draft: Draft): Promise<string | null> {
    for (const meta of draft.images) {
      const path = nativeAssetPath(root, draft.draft_id, meta.asset_id, meta.sha256)
      try {
        const stat = await filesystem.stat({ path, directory })
        if (stat.type !== 'file' || stat.size !== meta.byte_size) return '本机原图缺失或大小不匹配，已暂停提交。'
      } catch (error) {
        if (isInboxNotFound(error)) return '本机原图缺失，已暂停提交。'
        return '本机图片存储暂时不可读，草稿仍保留。'
      }
    }
    return null
  }

  async function readSubmissionRows(draftId: string): Promise<{ rows: StoredSubmissionRecord[]; invalid: boolean }> {
    const dir = `${nativeDraftDirectory(root, draftId)}/submissions`
    let entries: Array<{ name: string; type: string }>
    try { entries = (await filesystem.readdir({ path: dir, directory })).files }
    catch (error) { if (isInboxNotFound(error)) return { rows: [], invalid: false }; throw storageUnavailable() }
    const rows: StoredSubmissionRecord[] = []
    let invalid = false
    for (const entry of entries) {
      if (entry.type !== 'file' || !entry.name.endsWith('.json')) continue
      try {
        const value = await readUtf8(`${dir}/${entry.name}`)
        const record = assertStoredSubmissionRecord(value, draftId)
        if (submissionFileName(record) !== entry.name) { invalid = true; continue }
        rows.push(record)
      } catch { invalid = true }
    }
    rows.sort((left, right) => left.sequence - right.sequence)
    return { rows, invalid }
  }

  async function readOutcomeRows(draftId: string): Promise<{ rows: StoredInboxSubmissionOutcomeRecord[]; invalid: boolean }> {
    const dir = `${nativeDraftDirectory(root, draftId)}/outcomes`
    let entries: Array<{ name: string; type: string }>
    try { entries = (await filesystem.readdir({ path: dir, directory })).files }
    catch (error) { if (isInboxNotFound(error)) return { rows: [], invalid: false }; throw storageUnavailable() }
    const rows: StoredInboxSubmissionOutcomeRecord[] = []
    let invalid = false
    for (const entry of entries) {
      if (entry.type !== 'file' || !entry.name.endsWith('.json')) continue
      try {
        const record = assertStoredOutcome(await readUtf8(`${dir}/${entry.name}`), draftId)
        if (outcomeFileName(record) !== entry.name) { invalid = true; continue }
        rows.push(record)
      } catch { invalid = true }
    }
    return { rows, invalid }
  }

  async function readReceiptRows(draftId: string): Promise<{ rows: StoredInboxReceiptRecord[]; invalid: boolean }> {
    const dir = `${nativeDraftDirectory(root, draftId)}/receipts`
    let entries: Array<{ name: string; type: string }>
    try { entries = (await filesystem.readdir({ path: dir, directory })).files }
    catch (error) { if (isInboxNotFound(error)) return { rows: [], invalid: false }; throw storageUnavailable() }
    const rows: StoredInboxReceiptRecord[] = []
    let invalid = false
    for (const entry of entries) {
      if (entry.type !== 'file' || !entry.name.endsWith('.json')) continue
      try {
        const record = assertStoredInboxReceiptRecord(await readUtf8(`${dir}/${entry.name}`), { draftId })
        if (receiptFileName(record.receipt) !== entry.name) { invalid = true; continue }
        rows.push(record)
      } catch { invalid = true }
    }
    return { rows, invalid }
  }

  async function readStatusRows(draftId: string, serverId: string, manifestSha256: string, receipt: InboxReceipt): Promise<{ rows: StoredInboxStatusRecord[]; invalid: boolean }> {
    const dir = `${nativeDraftDirectory(root, draftId)}/statuses`
    let entries: Array<{ name: string; type: string }>
    try { entries = (await filesystem.readdir({ path: dir, directory })).files }
    catch (error) { if (isInboxNotFound(error)) return { rows: [], invalid: false }; throw storageUnavailable() }
    const rows: StoredInboxStatusRecord[] = []
    let invalid = false
    for (const entry of entries) {
      if (entry.type !== 'file' || !entry.name.endsWith('.json') || !entry.name.startsWith(`${serverId}-${manifestSha256}-`)) continue
      try {
        const record = assertStoredInboxStatusRecord(await readUtf8(`${dir}/${entry.name}`), receipt)
        rows.push(record)
      } catch { invalid = true }
    }
    rows.sort((left, right) => Date.parse(left.status.checked_at) - Date.parse(right.status.checked_at) || left.saved_at.localeCompare(right.saved_at))
    return { rows, invalid }
  }

  async function buildView(draft: Draft): Promise<{ view: DraftView; invalidAuxiliary: boolean }> {
    let readOnly = false
    let warning: string | null = null
    const assetWarning = await inspectAssets(draft)
    if (assetWarning) { readOnly = true; warning = assetWarning }

    let submissions: StoredSubmissionRecord[] = []
    let submissionPresent = false
    let invalidAuxiliary = false
    try {
      const scan = await readSubmissionRows(draft.draft_id)
      submissions = scan.rows
      submissionPresent = scan.rows.length > 0 || scan.invalid
      if (scan.invalid) { readOnly = true; invalidAuxiliary = true; warning ||= '本机提交意图有损坏记录，已暂停提交。' }
      if (scan.rows.some((item, index) => item.sequence !== index + 1)) {
        readOnly = true; invalidAuxiliary = true; warning ||= '本机提交序号不连续，已暂停提交。'
      }
      if (new Set(scan.rows.map(item => item.server_id)).size > 1) {
        readOnly = true; invalidAuxiliary = true; warning ||= '草稿已绑定不同电脑，已暂停提交。'
      }
    } catch {
      submissionPresent = true
      readOnly = true; invalidAuxiliary = true; warning ||= '本机提交意图暂时不可读，先确认电脑回执。'
    }
    const latestSubmission = submissions.at(-1) ?? null
    let submission: SubmissionManifest | null = null
    if (latestSubmission) {
      try {
        const parsed = JSON.parse(latestSubmission.manifest_json) as unknown
        submission = assertManifestForDraft(parsed, draft, latestSubmission.server_id)
      } catch {
        readOnly = true; invalidAuxiliary = true; warning ||= '本机提交意图与原草稿不匹配，已保留原图。'
      }
    }

    let staleOutcome: StoredInboxSubmissionOutcomeRecord | null = null
    if (latestSubmission) {
      try {
        const outcomeScan = await readOutcomeRows(draft.draft_id)
        if (outcomeScan.invalid) throw new Error('invalid_outcome')
        staleOutcome = highestOutcome(outcomeScan.rows.filter(item => item.sequence === latestSubmission.sequence &&
          item.server_id === latestSubmission.server_id && item.manifest_sha256 === latestSubmission.manifest_sha256))
      } catch {
        readOnly = true; invalidAuxiliary = true; warning ||= '本机提交确认记录未知或损坏，仍按待确认处理。'
      }
    }

    let receipt: InboxReceipt | null = null
    let status: InboxDraftStatus | null = null
    if (latestSubmission) {
      const matches: StoredInboxReceiptRecord[] = []
      try {
        const receiptScan = await readReceiptRows(draft.draft_id)
        if (receiptScan.invalid) { readOnly = true; invalidAuxiliary = true; warning ||= '本机收到未知或损坏回执，未标记为已接收。' }
        for (const item of receiptScan.rows) {
          if (item.receipt.server_id === latestSubmission.server_id) matches.push(item)
        }
        if (new Set(matches.map(item => `${item.receipt.manifest_sha256}/${item.receipt.receipt_id}`)).size > 1) {
          readOnly = true; invalidAuxiliary = true; warning ||= '本机发现冲突的电脑回执，未标记为已接收。'
        }
        const candidate = matches.find(item => item.receipt.manifest_sha256 === latestSubmission.manifest_sha256)
        if (candidate && submission) {
          const checked = assertInboxReceipt(candidate.receipt, {
            draftId: draft.draft_id,
            serverId: latestSubmission.server_id,
            manifestSha256: latestSubmission.manifest_sha256,
            purpose: submission.purpose
          })
          receipt = checked
        }
        if (matches.some(item => item.receipt.manifest_sha256 !== latestSubmission.manifest_sha256)) {
          readOnly = true; invalidAuxiliary = true; warning ||= '电脑回执与当前固定提交意图不匹配，未标记为已接收。'
          receipt = null
        }
      } catch {
        readOnly = true; invalidAuxiliary = true; warning ||= '本机回执暂时不可读，未标记为已接收。'
      }
      if (receipt) {
        try {
          const statusScan = await readStatusRows(draft.draft_id, receipt.server_id, receipt.manifest_sha256, receipt)
          if (statusScan.invalid) { readOnly = true; invalidAuxiliary = true; warning ||= '本机处理状态有损坏记录，已保留有效回执。' }
          const latestStatus = statusScan.rows.at(-1)
          if (latestStatus) status = assertInboxDraftStatus(latestStatus.status, receipt)
        } catch {
          readOnly = true; invalidAuxiliary = true; warning ||= '本机处理状态暂时不可读，已保留有效回执。'
        }
      }
    } else if (submissionPresent) {
      // Even an unreadable submit record could have crossed the process boundary.
      warning ||= '提交状态待确认；连接原电脑后可安全检查回执。'
    }

    let delivery: DraftView['delivery'] = receipt ? 'received' : submissionPresent ? 'unconfirmed' : 'local'
    if (!submission && latestSubmission) delivery = 'unconfirmed'
    if (staleOutcome && !receipt && !invalidAuxiliary) warning ||= '电脑已确认该提交未接收，可重新读取目标后另选。'
    return {
      view: { draft, receipt, status, submission, submission_outcome: receipt || invalidAuxiliary ? null : staleOutcome?.resolution ?? null, delivery, read_only: readOnly, warning },
      invalidAuxiliary
    }
  }

  async function listInternal(includeDirectoryBytes = false): Promise<{ drafts: DraftView[]; invalid_count: number; total_file_bytes: number }> {
    await ensureDirectory(root)
    let entries: Array<{ name: string; type: string }>
    try { entries = (await filesystem.readdir({ path: root, directory })).files }
    catch { throw storageUnavailable() }
    const tombstones = await readTombstones()
    const drafts: DraftView[] = []
    let invalid = 0
    for (const entry of entries) {
      if (entry.name === 'deletions' || entry.type !== 'directory') continue
      const draftId = normalizeInboxUuid(entry.name)
      if (!draftId) { invalid += 1; continue }
      if (tombstones.has(draftId)) continue
      try {
        const path = `${nativeDraftDirectory(root, draftId)}/draft.json`
        // A valid UUID directory without its final manifest is an interrupted, uncommitted write.
        // It is never shown as a draft or treated as an unknown schema; its bytes still count toward quota.
        if (!await fileExists(path)) continue
        const draft = await draftPayload(path, draftId)
        const built = await buildView(draft)
        drafts.push(built.view)
        if (built.invalidAuxiliary) invalid += 1
      } catch { invalid += 1 }
    }
    const total_file_bytes = includeDirectoryBytes ? await directoryBytes(root) : 0
    drafts.sort((left, right) => Date.parse(right.draft.created_at) - Date.parse(left.draft.created_at) || left.draft.draft_id.localeCompare(right.draft.draft_id))
    return { drafts, invalid_count: invalid, total_file_bytes }
  }

  async function readTombstones(): Promise<Set<string>> {
    const path = `${root}/deletions`
    let entries: Array<{ name: string; type: string }>
    try { entries = (await filesystem.readdir({ path, directory })).files }
    catch (error) { if (isInboxNotFound(error)) return new Set(); throw storageUnavailable() }
    const result = new Set<string>()
    for (const entry of entries) {
      if (entry.type !== 'file' || !entry.name.endsWith('.json')) continue
      const id = normalizeInboxUuid(entry.name.slice(0, -5))
      if (!id) continue
      try {
        const value = await readUtf8(`${path}/${entry.name}`)
        const record = assertDeletion(value, id)
        if (record.draft_id === id) result.add(id)
      } catch { /* Invalid tombstones are kept visible as an invalid scan item. */ }
    }
    return result
  }

  async function directoryBytes(path: string): Promise<number> {
    let entries: Array<{ name: string; type: string }>
    try { entries = (await filesystem.readdir({ path, directory })).files }
    catch (error) { if (isInboxNotFound(error)) return 0; throw storageUnavailable() }
    let total = 0
    for (const entry of entries) {
      const child = `${path}/${entry.name}`
      if (entry.type === 'directory') total += await directoryBytes(child)
      else if (entry.type === 'file') {
        try { total += (await filesystem.stat({ path: child, directory })).size }
        catch { throw storageUnavailable() }
      }
      if (!Number.isSafeInteger(total) || total > Number.MAX_SAFE_INTEGER) throw new InboxStoreError('quota_exceeded', '本机收件箱占用无法安全确认。')
    }
    return total
  }

  async function assertQuota(draft: Draft): Promise<void> {
    const scan = await listInternal(true)
    if (scan.invalid_count > 0) throw new InboxStoreError('draft_read_only', '本机收件箱包含不可读取记录，已暂停新增以避免覆盖或超出配额。')
    if (scan.drafts.length >= 100) throw new InboxStoreError('quota_exceeded', '本机最多保存100份未删除草稿。')
    const imageBytes = draft.images.reduce((sum, image) => sum + image.byte_size, 0)
    if (scan.total_file_bytes + imageBytes + MAX_DRAFT_RECORD_BYTES > 512 * 1024 * 1024) throw new InboxStoreError('quota_exceeded', '本机收件箱空间达到512 MiB上限，请先明确删除旧草稿。')
  }

  async function writeUniqueJson(path: string, serialized: string, parse: (value: unknown) => unknown, same: (left: unknown, right: unknown) => boolean): Promise<unknown> {
    const parent = parentPath(path)
    const finalName = path.slice(path.lastIndexOf('/') + 1)
    await ensureDirectory(parent)
    if (await fileExists(path)) {
      const current = await readUtf8(path)
      const checked = parse(current)
      const proposed = parse(JSON.parse(serialized) as unknown)
      if (same(checked, proposed)) return checked
      throw conflictForPath(path)
    }
    const stagingPath = `${parent}/.${finalName}.tmp-${newStageId()}`
    try {
      await filesystem.writeFile({ path: stagingPath, directory, data: serialized, encoding: Encoding.UTF8, recursive: true })
      const stagedRaw = await readUtf8(stagingPath)
      const staged = parse(stagedRaw)
      const proposed = parse(JSON.parse(serialized) as unknown)
      if (!same(staged, proposed)) throw new InboxStoreError('storage_readback_failed', '本机暂存记录读回不一致，原草稿仍保留。')
      if (await fileExists(path)) {
        const current = parse(await readUtf8(path))
        if (!same(current, proposed)) throw conflictForPath(path)
        await cleanupStage(stagingPath, filesystem, directory)
        return current
      }
      try { await filesystem.rename({ from: stagingPath, to: path, directory, toDirectory: directory }) }
      catch (error) {
        if (await fileExists(path)) {
          const raced = parse(await readUtf8(path))
          if (same(raced, proposed)) { await cleanupStage(stagingPath, filesystem, directory); return raced }
          throw conflictForPath(path)
        }
        throw error
      }
      const committed = parse(await readUtf8(path))
      if (!same(committed, proposed)) throw new InboxStoreError('storage_readback_failed', '本机记录提交后校验不一致，原草稿仍保留。')
      return committed
    } catch (error) {
      await cleanupStage(stagingPath, filesystem, directory)
      if (error instanceof InboxStoreError || error instanceof InboxValidationError) throw error
      throw writeFailed()
    }
  }

  async function saveNativeAsset(draft: Draft, meta: Draft['images'][number], blob: Blob): Promise<void> {
    const finalPath = nativeAssetPath(root, draft.draft_id, meta.asset_id, meta.sha256)
    const path = parentPath(finalPath)
    await ensureDirectory(path)
    if (blob.size !== meta.byte_size) throw new InboxStoreError('asset_invalid', '图片大小在暂存期间发生变化。')
    const finalExists = await fileExists(finalPath)
    if (finalExists) {
      const existing = await readAssetBytes(draft, meta.asset_id)
      existing.fill(0)
      throw new InboxStoreError('draft_conflict', '本机已存在同名图片，原文件未覆盖。')
    }
    const stagePath = `${path}/.${meta.asset_id}.tmp-${newStageId()}`
    let bytes: Uint8Array | null = null
    let finalCreated = false
    try {
      bytes = new Uint8Array(await blob.arrayBuffer())
      assertAssetBytes(meta, bytes)
      const encoded = bytesToBase64(bytes)
      await filesystem.writeFile({ path: stagePath, directory, data: encoded, recursive: true })
      const stat = await filesystem.stat({ path: stagePath, directory })
      if (stat.type !== 'file' || stat.size !== meta.byte_size) throw new InboxStoreError('storage_readback_failed', '原图暂存读回大小不一致。')
      const read = await filesystem.readFile({ path: stagePath, directory })
      if (typeof read.data !== 'string') throw new Error()
      const stagedBytes = base64ToBytes(read.data)
      assertAssetBytes(meta, stagedBytes)
      stagedBytes.fill(0)
      // renameFile may remove its destination, so check after staging and never replace it.
      if (await fileExists(finalPath)) throw new InboxStoreError('draft_conflict', '提交前发现相同图片路径已存在，原文件未覆盖。')
      try { await filesystem.rename({ from: stagePath, to: finalPath, directory, toDirectory: directory }) }
      catch (error) {
        if (await fileExists(finalPath)) throw new InboxStoreError('draft_conflict', '图片路径发生冲突，原文件未覆盖。')
        throw error
      }
      finalCreated = true
      const committedStat = await filesystem.stat({ path: finalPath, directory })
      if (committedStat.type !== 'file' || committedStat.size !== meta.byte_size) throw new InboxStoreError('storage_readback_failed', '原图提交后大小校验失败。')
      const committed = await filesystem.readFile({ path: finalPath, directory })
      if (typeof committed.data !== 'string') throw new Error()
      const committedBytes = base64ToBytes(committed.data)
      assertAssetBytes(meta, committedBytes)
      committedBytes.fill(0)
    } catch (error) {
      await cleanupStage(stagePath, filesystem, directory)
      if (finalCreated) {
        try { await filesystem.deleteFile({ path: finalPath, directory }) } catch { /* This method created this uncommitted asset path. */ }
      }
      if (error instanceof InboxStoreError || error instanceof InboxValidationError) throw error
      throw writeFailed()
    } finally {
      bytes?.fill(0)
    }
  }

  async function removeCorruptOwnedTarget(path: string, permit: BackupRestorePermit, targetKey: string): Promise<void> {
    if (permit.target_key !== targetKey || !await permit.isCurrent()) throw new InboxStoreError('submission_conflict', '半写目标不属于当前待恢复备份，未修复。')
    let stat: Awaited<ReturnType<FilesystemPlugin['stat']>>
    try { stat = await filesystem.stat({ path, directory }) }
    catch (error) { if (isInboxNotFound(error)) return; throw storageUnavailable() }
    if (stat.type !== 'file') throw new InboxStoreError('submission_conflict', '当前备份目标不是本次可安全修复的文件。')
    try { await filesystem.deleteFile({ path, directory }) }
    catch { throw new InboxStoreError('storage_write_failed', '无法修复本次备份创建的半写目标；可继续重试。') }
  }

  async function restoreNativeAsset(draft: Draft, meta: Draft['images'][number], bytes: Uint8Array, permit: BackupRestorePermit): Promise<void> {
    assertAssetBytes(meta, bytes)
    const finalPath = nativeAssetPath(root, draft.draft_id, meta.asset_id, meta.sha256)
    const assetDirectory = parentPath(finalPath)
    await ensureDirectory(assetDirectory)
    if (await fileExists(finalPath)) {
      try {
        const existing = await readAssetBytes(draft, meta.asset_id)
        const equal = bytesEqual(existing, bytes)
        existing.fill(0)
        if (!equal) throw new InboxStoreError('draft_conflict', '已有同身份草稿图片内容不同，未覆盖原图片。')
        return
      } catch (error) {
        if (!(error instanceof InboxStoreError) || error.code !== 'asset_invalid') throw error
        await removeCorruptOwnedTarget(finalPath, permit, inboxDraftRestoreTargetKey(draft.draft_id))
      }
    }
    const stagePath = `${assetDirectory}/.${meta.asset_id}.import-${newStageId()}`
    try {
      await filesystem.writeFile({ path: stagePath, directory, data: bytesToBase64(bytes), recursive: true })
      const staged = await filesystem.readFile({ path: stagePath, directory })
      if (typeof staged.data !== 'string') throw new Error()
      const stagedBytes = base64ToBytes(staged.data)
      assertAssetBytes(meta, stagedBytes)
      stagedBytes.fill(0)
      if (await fileExists(finalPath)) {
        try {
          const raced = await readAssetBytes(draft, meta.asset_id)
          const equal = bytesEqual(raced, bytes)
          raced.fill(0)
          if (!equal) throw new InboxStoreError('draft_conflict', '提交前发现不同的同身份草稿图片，未覆盖原图片。')
          await cleanupStage(stagePath, filesystem, directory)
          return
        } catch (error) {
          if (!(error instanceof InboxStoreError) || error.code !== 'asset_invalid') throw error
          await removeCorruptOwnedTarget(finalPath, permit, inboxDraftRestoreTargetKey(draft.draft_id))
        }
      }
      try { await filesystem.rename({ from: stagePath, to: finalPath, directory, toDirectory: directory }) }
      catch (error) {
        if (await fileExists(finalPath)) {
          try {
            const raced = await readAssetBytes(draft, meta.asset_id)
            const equal = bytesEqual(raced, bytes)
            raced.fill(0)
            if (equal) { await cleanupStage(stagePath, filesystem, directory); return }
            throw new InboxStoreError('draft_conflict', '原生文件目标已存在不同图片，未覆盖。')
          } catch (readError) {
            if (!(readError instanceof InboxStoreError) || readError.code !== 'asset_invalid') throw readError
            await removeCorruptOwnedTarget(finalPath, permit, inboxDraftRestoreTargetKey(draft.draft_id))
          }
        }
        throw error
      }
      const committed = await readAssetBytes(draft, meta.asset_id)
      const equal = bytesEqual(committed, bytes)
      committed.fill(0)
      if (!equal) throw new InboxStoreError('storage_readback_failed', '恢复后的草稿图片读回不一致。')
    } catch (error) {
      await cleanupStage(stagePath, filesystem, directory)
      if (error instanceof InboxStoreError || error instanceof InboxValidationError) throw error
      throw writeFailed()
    }
  }

  async function saveTombstone(record: InboxDeletionRecord): Promise<void> {
    const path = `${root}/deletions/${record.draft_id}.json`
    await writeUniqueJson(path, JSON.stringify(record), value => assertDeletion(value, record.draft_id), sameJson)
  }

  async function strictJsonRows<T>(
    path: string,
    parse: (value: unknown) => T,
    filenameMatches: (filename: string, value: T) => boolean,
    budget: PersonalBackupExportBudget
  ): Promise<T[]> {
    let entries: Array<{ name: string; type: string }>
    try { entries = (await filesystem.readdir({ path, directory })).files }
    catch (error) { if (isInboxNotFound(error)) return []; throw storageUnavailable() }
    const records: T[] = []
    for (const entry of entries) {
      if (entry.name.startsWith('.')) continue
      if (entry.type !== 'file' || !entry.name.endsWith('.json')) throw new InboxStoreError('draft_read_only', '本机收件箱包含未知的已提交文件，无法安全导出完整备份。')
      const filePath = `${path}/${entry.name}`
      let stat: Awaited<ReturnType<FilesystemPlugin['stat']>>
      try { stat = await filesystem.stat({ path: filePath, directory }) }
      catch { throw storageUnavailable() }
      if (stat.type !== 'file' || !Number.isSafeInteger(stat.size) || stat.size < 0 || budget.serialized_record_bytes + stat.size > MAX_PERSONAL_BACKUP_FILE_BYTES) {
        throw new BackupValidationError('file_too_large', '收件箱历史超过64 MiB备份读取预算；未删除或截取任何资料')
      }
      const record = parse(await readStrictJsonForExport(filePath))
      if (!filenameMatches(entry.name, record)) throw new InboxStoreError('draft_read_only', '本机收件箱索引与记录内容不匹配，无法安全导出完整备份。')
      chargeBackupRecord(budget, record)
      records.push(record)
    }
    return records
  }

  async function strictExportAll(budget: PersonalBackupExportBudget): Promise<InboxPortableRecords> {
    let rootEntries: Array<{ name: string; type: string }>
    try { rootEntries = (await filesystem.readdir({ path: root, directory })).files }
    catch (error) {
      if (isInboxNotFound(error)) return { drafts: [], assets: [], submissions: [], outcomes: [], receipts: [], statuses: [], deletions: [] }
      throw storageUnavailable()
    }
    const deletions = await strictJsonRows(`${root}/deletions`, value => assertInboxDeletionRecord(value),
      (filename, record) => filename === `${record.draft_id}.json`, budget)
    const deletedIds = new Set(deletions.map(item => item.draft_id))

    const drafts: StoredDraftRecord[] = []
    const liveDraftPaths = new Map<string, Draft>()
    for (const entry of rootEntries) {
      if (entry.name.startsWith('.') || entry.name === 'deletions') continue
      const id = normalizeInboxUuid(entry.name)
      if (entry.type !== 'directory' || !id) throw new InboxStoreError('draft_read_only', '本机收件箱含未知目录，无法安全导出完整备份。')
      if (deletedIds.has(id)) continue // A tombstone is the commit point; ignore residual files of an intentionally deleted draft.
      const dir = nativeDraftDirectory(root, id)
      const manifestPath = `${dir}/draft.json`
      if (!await fileExists(manifestPath)) continue // Interrupted pre-commit directory; no visible draft was committed.
      const manifestStat = await filesystem.stat({ path: manifestPath, directory })
      if (manifestStat.type !== 'file' || !Number.isSafeInteger(manifestStat.size) || manifestStat.size < 0 || budget.serialized_record_bytes + manifestStat.size > MAX_PERSONAL_BACKUP_FILE_BYTES) {
        throw new BackupValidationError('file_too_large', '草稿元数据超过64 MiB备份读取预算')
      }
      const record = assertStoredDraftRecord(await readStrictJsonForExport(manifestPath, MAX_DRAFT_RECORD_BYTES), id).record
      chargeBackupRecord(budget, record)
      const checked = assertStoredDraftRecord(record, id)
      drafts.push(checked.record)
      liveDraftPaths.set(id, checked.draft)

      let children: Array<{ name: string; type: string }>
      try { children = (await filesystem.readdir({ path: dir, directory })).files }
      catch { throw storageUnavailable() }
      for (const child of children) {
        if (child.name.startsWith('.') || child.name === 'draft.json' ||
            ['assets', 'submissions', 'outcomes', 'receipts', 'statuses'].includes(child.name)) continue
        throw new InboxStoreError('draft_read_only', '草稿目录包含未知的已提交内容，无法安全导出完整备份。')
      }
    }
    if (drafts.length > 100) throw new BackupValidationError('record_limit', '有效草稿数超过100份备份上限')

    let totalImageBytes = 0
    for (const draft of liveDraftPaths.values()) for (const image of draft.images) totalImageBytes += image.byte_size
    if (!Number.isSafeInteger(totalImageBytes) || budget.original_image_bytes + totalImageBytes > 32 * 1024 * 1024) {
      throw new BackupValidationError('images_too_large', '收件箱原图总量超过32 MiB备份上限；未删除或截取任何原图')
    }
    const imageEntries: InboxPortableRecords['assets'] = []
    for (const [draftId, draft] of liveDraftPaths) {
      const assetsDir = `${nativeDraftDirectory(root, draftId)}/assets`
      let files: Array<{ name: string; type: string }>
      try { files = (await filesystem.readdir({ path: assetsDir, directory })).files }
      catch (error) { if (isInboxNotFound(error) && draft.images.length === 0) files = []; else throw new InboxStoreError('asset_invalid', '草稿原图目录缺失，整份备份已拒绝。') }
      const expectedNames = new Set(draft.images.map(image => `${image.asset_id}-${image.sha256}.bin`))
      for (const file of files) {
        if (file.name.startsWith('.')) continue
        if (file.type !== 'file' || !expectedNames.has(file.name)) throw new InboxStoreError('asset_invalid', '草稿原图目录包含未知或孤儿文件，整份备份已拒绝。')
      }
      if (files.filter(file => file.type === 'file' && !file.name.startsWith('.')).length !== expectedNames.size) {
        throw new InboxStoreError('asset_invalid', '草稿原图数量与清单不符，整份备份已拒绝。')
      }
      for (const meta of draft.images) {
        preflightBackupImage(budget, meta.byte_size)
        const path = nativeAssetPath(root, draftId, meta.asset_id, meta.sha256)
        const stat = await filesystem.stat({ path, directory })
        if (stat.type !== 'file' || stat.size !== meta.byte_size) throw new InboxStoreError('asset_invalid', '草稿原图大小与清单不符，整份备份已拒绝。')
        const bytes = await readAssetBytes(draft, meta.asset_id)
        imageEntries.push({ draft_id: draftId, asset_id: meta.asset_id, bytes })
      }
    }

    const submissions: StoredSubmissionRecord[] = []
    const outcomes: Array<StoredInboxSubmissionOutcomeRecord & { draft_id: string }> = []
    const receipts: StoredInboxReceiptRecord[] = []
    const statuses: StoredInboxStatusRecord[] = []
    for (const draftId of liveDraftPaths.keys()) {
      submissions.push(...await strictJsonRows(`${nativeDraftDirectory(root, draftId)}/submissions`,
        value => assertStoredSubmissionRecord(value, draftId),
        (filename, record) => filename === submissionFileName(record), budget))
      outcomes.push(...await strictJsonRows(`${nativeDraftDirectory(root, draftId)}/outcomes`,
        value => assertStoredInboxSubmissionOutcomeRecord(value, draftId) as StoredInboxSubmissionOutcomeRecord & { draft_id: string },
        (filename, record) => filename === outcomeFileName(record), budget))
      receipts.push(...await strictJsonRows(`${nativeDraftDirectory(root, draftId)}/receipts`,
        value => assertStoredInboxReceiptRecord(value, { draftId }),
        (filename, record) => filename === receiptFileName(record.receipt), budget))
      statuses.push(...await strictJsonRows(`${nativeDraftDirectory(root, draftId)}/statuses`,
        value => assertStoredInboxStatusRecord(value),
        (filename, record) => filename.startsWith(`${record.status.receipt.server_id}-${record.status.receipt.manifest_sha256}-`) && filename.endsWith('.json'), budget))
    }
    const inbox: InboxPortableRecords = {
      drafts: drafts.sort((a, b) => assertStoredDraftRecord(a).draft.draft_id.localeCompare(assertStoredDraftRecord(b).draft.draft_id)),
      assets: imageEntries,
      submissions: submissions.sort((a, b) => JSON.parse(a.manifest_json).draft_id.localeCompare(JSON.parse(b.manifest_json).draft_id) || a.sequence - b.sequence),
      outcomes: outcomes.sort((a, b) => a.draft_id.localeCompare(b.draft_id) || a.sequence - b.sequence || a.resolution.localeCompare(b.resolution)),
      receipts: receipts.sort((a, b) => a.receipt.draft_id.localeCompare(b.receipt.draft_id)),
      statuses: statuses.sort((a, b) => a.status.receipt.draft_id.localeCompare(b.status.receipt.draft_id) || a.status.checked_at.localeCompare(b.status.checked_at)),
      deletions: deletions.sort((a, b) => a.draft_id.localeCompare(b.draft_id))
    }
    return inbox
  }

  async function readOrRepairNativeJson<T>(
    path: string,
    expected: T,
    parseAny: (value: unknown) => T,
    parseExpected: (value: unknown) => T,
    same: (left: T, right: T) => boolean,
    permit: BackupRestorePermit,
    targetKey: string
  ): Promise<T | null> {
    if (permit.target_key !== targetKey || !await permit.isCurrent()) throw new InboxStoreError('submission_conflict', '当前备份恢复目标未获允许。')
    const rawText = await readRestoreTargetText(path)
    if (rawText === null) return null
    let raw: unknown
    try { raw = JSON.parse(rawText) as unknown }
    catch {
      await removeCorruptOwnedTarget(path, permit, targetKey)
      return null
    }
    try { assertNoDuplicateJsonKeys(rawText) }
    catch (error) {
      if (error instanceof BackupValidationError && error.code === 'duplicate_key') {
        await removeCorruptOwnedTarget(path, permit, targetKey)
        return null
      }
      throw new InboxStoreError('draft_read_only', '恢复目标JSON无法安全确认，已保留原文件。')
    }
    let unbound: T
    try { unbound = parseAny(raw) }
    catch (error) {
      if (error instanceof InboxValidationError && error.code === 'unsupported_schema') {
        throw new InboxStoreError('draft_read_only', '恢复目标含未知记录版本，未覆盖。')
      }
      if (error instanceof InboxValidationError && !['invalid_hash', 'invalid_wire', 'invalid_draft', 'invalid_asset', 'invalid_submission', 'invalid_receipt', 'invalid_status'].includes(error.code)) {
        throw new InboxStoreError('draft_read_only', '恢复目标无法确认，未覆盖。')
      }
      await removeCorruptOwnedTarget(path, permit, targetKey)
      return null
    }
    if (!same(unbound, expected)) throw new InboxStoreError('submission_conflict', '当前目标是另一份合法记录，未覆盖。')
    const checked = parseExpected(raw)
    if (!same(checked, expected)) throw new InboxStoreError('submission_conflict', '当前目标身份与待恢复记录不同，未覆盖。')
    return checked
  }

  async function restoreUniqueNativeJson<T>(
    path: string,
    record: T,
    parseAny: (value: unknown) => T,
    parseExpected: (value: unknown) => T,
    same: (left: T, right: T) => boolean,
    permit: BackupRestorePermit,
    targetKey: string
  ): Promise<T> {
    const existing = await readOrRepairNativeJson(path, record, parseAny, parseExpected, same, permit, targetKey)
    if (existing) return existing
    const serialized = JSON.stringify(record)
    const saved = await writeUniqueJson(path, serialized, parseExpected, (left, right) => same(parseExpected(left), parseExpected(right)))
    const checked = parseExpected(saved)
    if (!same(checked, record)) throw new InboxStoreError('storage_readback_failed', '恢复记录读回不一致；原有内容未覆盖。')
    return checked
  }

  async function restoreDraftNative(input: StoredDraftRecord, assets: ReadonlyMap<string, Uint8Array>, permit: BackupRestorePermit): Promise<StoredDraftRecord> {
    const checked = assertStoredDraftRecord(input)
    const draft = checked.draft
    if (assets.size !== draft.images.length || draft.images.some(meta => !assets.has(meta.asset_id))) throw new InboxStoreError('asset_invalid', '恢复图片与草稿清单不完全匹配。')
    const dir = nativeDraftDirectory(root, draft.draft_id)
    if ((await readTombstones()).has(draft.draft_id)) throw new InboxStoreError('draft_conflict', '同身份草稿已有删除标记，拒绝复活。')
    const targetKey = inboxDraftRestoreTargetKey(draft.draft_id)
    const manifestPath = `${dir}/draft.json`
    const expectedRecord = await readOrRepairNativeJson(manifestPath, checked.record,
      value => assertStoredDraftRecord(value).record,
      value => assertStoredDraftRecord(value, draft.draft_id).record,
      sameStoredDraftRecord, permit, targetKey)
    await ensureDirectory(dir)
    if (permit.target_key !== targetKey || !await permit.isCurrent()) throw new InboxStoreError('submission_conflict', '当前备份恢复目标未获允许。')
    for (const meta of draft.images) {
      const bytes = assets.get(meta.asset_id)
      if (!bytes) throw new InboxStoreError('asset_invalid', '恢复草稿缺少原图字节。')
      await restoreNativeAsset(draft, meta, bytes, permit)
    }
    const saved = expectedRecord ?? await restoreUniqueNativeJson(manifestPath, checked.record,
      value => assertStoredDraftRecord(value).record,
      value => assertStoredDraftRecord(value, draft.draft_id).record,
      sameStoredDraftRecord, permit, targetKey)
    for (const meta of draft.images) {
      const bytes = await readAssetBytes(draft, meta.asset_id)
      bytes.fill(0)
    }
    return saved
  }

  async function restoreAux<T>(
    path: string,
    input: T,
    parseAny: (value: unknown) => T,
    parseExpected: (value: unknown) => T,
    same: (left: T, right: T) => boolean,
    permit: BackupRestorePermit,
    targetKey: string
  ): Promise<T> {
    return restoreUniqueNativeJson(path, parseExpected(input), parseAny, parseExpected, same, permit, targetKey)
  }

  async function listDrafts(): Promise<InboxDraftScanResult> {
    const result = await listInternal()
    return { drafts: result.drafts, invalid_count: result.invalid_count }
  }

  const store: InboxStore = {
    async createDraft(input, assets) {
      return withNativeWriteLock(async () => {
        const draft = assertDraft(input)
        if (assets.size !== draft.images.length || draft.images.some(image => !assets.has(image.asset_id))) throw new InboxStoreError('asset_invalid', '图片字节与草稿清单不匹配。')
        for (const image of draft.images) {
          const blob = assets.get(image.asset_id)
          if (!blob) throw new InboxStoreError('asset_invalid', '草稿图片字节缺失。')
          await validateBlob(image, blob)
        }
        await ensureDirectory(root)
        await assertQuota(draft)
        const dir = nativeDraftDirectory(root, draft.draft_id)
        if (await fileExists(`${dir}/draft.json`)) throw new InboxStoreError('draft_conflict', '这份草稿身份已存在，原资料未覆盖。')
        const createdAssetPaths: string[] = []
        let readBack: ReturnType<typeof assertStoredDraftRecord> | null = null
        try {
          await ensureDirectory(dir)
          for (const image of draft.images) {
            const blob = assets.get(image.asset_id)
            if (!blob) throw new InboxStoreError('asset_invalid', '草稿图片字节缺失。')
            await saveNativeAsset(draft, image, blob)
            createdAssetPaths.push(nativeAssetPath(root, draft.draft_id, image.asset_id, image.sha256))
          }
          const wire = createDraftWire(draft)
          const record: StoredDraftRecord = { storage_schema_version: 1, saved_at: new Date().toISOString(), wire }
          const path = `${dir}/draft.json`
          const written = await writeUniqueJson(path, JSON.stringify(record), value => assertStoredDraftRecord(value, draft.draft_id).record, sameDraftRecord)
          readBack = assertStoredDraftRecord(written, draft.draft_id)
          if (readBack.record.wire.payload_json !== wire.payload_json || readBack.record.wire.payload_sha256 !== wire.payload_sha256) {
            throw new InboxStoreError('storage_readback_failed', '草稿清单提交后无法确认原文。')
          }
          for (const image of draft.images) {
            const bytes = await readAssetBytes(draft, image.asset_id)
            bytes.fill(0)
          }
          return readBack.record
        } catch (error) {
          // Never remove a possible commit: rename/readback can fail after the final manifest landed.
          let manifestExists = true
          try { manifestExists = await fileExists(`${dir}/draft.json`) }
          catch { manifestExists = true }
          if (!manifestExists && !readBack) {
            for (const path of createdAssetPaths) {
              try { await filesystem.deleteFile({ path, directory }) } catch { /* Only this attempt's new asset paths. */ }
            }
          }
          throw error
        }
      })
    },
    async listDrafts() { return listDrafts() },
    async exportAll(budget = createBackupExportBudget()) {
      return withNativeWriteLock(() => strictExportAll(budget))
    },
    async restoreDraft(record, assets, permit) {
      return withNativeWriteLock(() => restoreDraftNative(record, assets, permit))
    },
    async restoreSubmission(input, permit) {
      return withNativeWriteLock(async () => {
        const anyRecord = assertStoredSubmissionRecord(input)
        const draftId = requireUuid(JSON.parse(anyRecord.manifest_json).draft_id)
        const record = assertStoredSubmissionRecord(input, draftId)
        const targetKey = inboxSubmissionRestoreTargetKey(record)
        if (permit.target_key !== targetKey || !await permit.isCurrent()) throw new InboxStoreError('submission_conflict', '当前固定提交恢复目标未获允许。')
        if (!await store.readDraft(draftId)) throw new InboxStoreError('draft_not_found', '恢复固定提交意图前找不到草稿。')
        const path = `${nativeDraftDirectory(root, draftId)}/submissions/${submissionFileName(record)}`
        const rows = await readSubmissionRows(draftId)
        if (rows.invalid || rows.rows.some((item, index) => item.sequence !== index + 1)) throw new InboxStoreError('draft_read_only', '现有固定提交历史不可安全恢复。')
        const current = rows.rows.find(item => item.sequence === record.sequence)
        if (current && !sameStoredSubmissionRecord(current, record)) throw new InboxStoreError('submission_conflict', '同序号已有不同固定提交意图，未覆盖。')
        const stored = await restoreAux(path, record,
          value => assertStoredSubmissionRecord(value),
          value => assertStoredSubmissionRecord(value, draftId), sameStoredSubmissionRecord, permit, targetKey)
        return stored
      })
    },
    async restoreOutcome(input, permit) {
      return withNativeWriteLock(async () => {
        const record = assertStoredInboxSubmissionOutcomeRecord(input)
        const draftId = record.draft_id
        const targetKey = inboxOutcomeRestoreTargetKey(record)
        if (permit.target_key !== targetKey || !await permit.isCurrent()) throw new InboxStoreError('submission_conflict', '当前提交结果恢复目标未获允许。')
        if (!await store.readDraft(draftId)) throw new InboxStoreError('draft_not_found', '恢复提交结果前找不到草稿。')
        const submissions = await readSubmissionRows(draftId)
        if (submissions.invalid || !submissions.rows.some(item => item.sequence === record.sequence && item.server_id === record.server_id && item.manifest_sha256 === record.manifest_sha256)) {
          throw new InboxStoreError('submission_conflict', '提交结果没有对应的固定意图，未写入。')
        }
        const path = `${nativeDraftDirectory(root, draftId)}/outcomes/${outcomeFileName(record)}`
        return restoreAux(path, record, value => assertStoredInboxSubmissionOutcomeRecord(value), value => assertStoredInboxSubmissionOutcomeRecord(value, draftId), sameStoredOutcomeRecord, permit, targetKey)
      })
    },
    async restoreReceipt(input, permit) {
      return withNativeWriteLock(async () => {
        const checked = assertStoredInboxReceiptRecord(input)
        const receipt = checked.receipt
        const targetKey = inboxReceiptRestoreTargetKey(checked)
        if (permit.target_key !== targetKey || !await permit.isCurrent()) throw new InboxStoreError('receipt_conflict', '当前接收回执恢复目标未获允许。')
        if (!await store.readDraft(receipt.draft_id)) throw new InboxStoreError('draft_not_found', '恢复接收回执前找不到草稿。')
        const submissions = await readSubmissionRows(receipt.draft_id)
        if (submissions.invalid || !submissions.rows.some(item => item.server_id === receipt.server_id && item.manifest_sha256 === receipt.manifest_sha256)) {
          throw new InboxStoreError('receipt_conflict', '接收回执没有对应的固定提交意图，未写入。')
        }
        const path = `${nativeDraftDirectory(root, receipt.draft_id)}/receipts/${receiptFileName(receipt)}`
        return restoreAux(path, checked,
          value => assertStoredInboxReceiptRecord(value),
          value => assertStoredInboxReceiptRecord(value, { draftId: receipt.draft_id, serverId: receipt.server_id, manifestSha256: receipt.manifest_sha256, purpose: receipt.purpose }),
          sameStoredInboxReceiptRecord, permit, targetKey)
      })
    },
    async restoreStatus(input, permit) {
      return withNativeWriteLock(async () => {
        const checked = assertStoredInboxStatusRecord(input)
        const status = checked.status
        const targetKey = inboxStatusRestoreTargetKey(checked)
        if (permit.target_key !== targetKey || !await permit.isCurrent()) throw new InboxStoreError('status_invalid', '当前处理状态恢复目标未获允许。')
        const receipt = await store.readReceipt(status.receipt.draft_id, status.receipt.server_id)
        if (!receipt || !sameReceipt(receipt.receipt, status.receipt)) throw new InboxStoreError('status_invalid', '恢复处理状态前找不到对应回执。')
        const dir = `${nativeDraftDirectory(root, status.receipt.draft_id)}/statuses`
        const suffix = `${status.checked_at.replace(/[^0-9A-Za-z]/g, '-')}-${checked.saved_at.replace(/[^0-9A-Za-z]/g, '-')}`
        const path = `${dir}/${status.receipt.server_id}-${status.receipt.manifest_sha256}-${suffix}.json`
        const rows = await strictJsonRows(dir, value => assertStoredInboxStatusRecord(value),
          (filename, row) => filename.startsWith(`${row.status.receipt.server_id}-${row.status.receipt.manifest_sha256}-`) && filename.endsWith('.json'), createBackupExportBudget())
        const existing = rows.find(row => sameStoredInboxStatusRecord(row, checked))
        if (existing) return existing
        return restoreAux(path, checked, value => assertStoredInboxStatusRecord(value), value => assertStoredInboxStatusRecord(value, status.receipt), sameStoredInboxStatusRecord, permit, targetKey)
      })
    },
    async restoreDeletion(input, permit) {
      return withNativeWriteLock(async () => {
        const record = assertInboxDeletionRecord(input)
        const targetKey = inboxDeletionRestoreTargetKey(record)
        if (permit.target_key !== targetKey || !await permit.isCurrent()) throw new InboxStoreError('draft_conflict', '当前删除标记恢复目标未获允许。')
        const draftPath = `${nativeDraftDirectory(root, record.draft_id)}/draft.json`
        if (await fileExists(draftPath)) throw new InboxStoreError('draft_conflict', '同身份存在有效草稿，不能恢复删除标记。')
        const path = `${root}/deletions/${record.draft_id}.json`
        const stored = await restoreAux(path, record, value => assertInboxDeletionRecord(value), value => assertInboxDeletionRecord(value, record.draft_id), sameDeletionRecord, permit, targetKey)
        return stored
      })
    },
    async readDraft(draftId) {
      const id = requireUuid(draftId)
      const tombstones = await readTombstones()
      if (tombstones.has(id)) return null
      const path = `${nativeDraftDirectory(root, id)}/draft.json`
      try { return await readDraftRecord(path, id) }
      catch (error) { if (isInboxNotFound(error)) return null; throw error }
    },
    async readDraftImage(draftId, assetId) {
      const bytes = await store.readDraftImageBytes(draftId, assetId)
      const record = await store.readDraft(draftId)
      if (!record) throw new InboxStoreError('draft_not_found', '找不到本机草稿。')
      const meta = assertStoredDraftRecord(record, draftId).draft.images.find(image => image.asset_id === assetId)
      if (!meta) throw new InboxStoreError('draft_not_found', '找不到这张本机图片。')
      const blobBytes = bytes.slice()
      const blob = new Blob([blobBytes.buffer as ArrayBuffer], { type: meta.mime_type })
      bytes.fill(0)
      return blob
    },
    async readDraftImageBytes(draftId, assetId) {
      const record = await store.readDraft(draftId)
      if (!record) throw new InboxStoreError('draft_not_found', '找不到本机草稿。')
      const checked = assertStoredDraftRecord(record, draftId)
      return readAssetBytes(checked.draft, assetId)
    },
    async readSubmission(draftId) {
      const id = requireUuid(draftId)
      const scan = await readSubmissionRows(id)
      if (scan.invalid) throw new InboxStoreError('draft_read_only', '本机提交意图包含损坏记录，已暂停提交。')
      if (scan.rows.some((item, index) => item.sequence !== index + 1)) throw new InboxStoreError('draft_read_only', '本机提交意图序号不连续，已暂停提交。')
      return scan.rows.at(-1) ?? null
    },
    async saveSubmission(record) {
      const draftId = requireUuid(record && JSON.parse(record.manifest_json).draft_id)
      const submission = assertStoredSubmissionRecord(record, draftId)
      return withNativeWriteLock(async () => {
        const storedDraft = await store.readDraft(draftId)
        if (!storedDraft) throw new InboxStoreError('draft_not_found', '本机草稿已删除，未保存提交意图。')
        const current = await store.readSubmission(draftId)
        if (current && current.server_id !== submission.server_id) throw new InboxStoreError('submission_conflict', '草稿已绑定另一台电脑，不能转投。')
        if (current && current.sequence === submission.sequence) {
          if (sameSubmission(current, submission)) return current
          throw new InboxStoreError('submission_conflict', '同一提交序号已有不同内容，原提交意图已保留。')
        }
        if (submission.sequence !== (current?.sequence ?? 0) + 1) throw new InboxStoreError('submission_conflict', '提交意图序号已变化，请重新读取草稿。')
        const path = `${nativeDraftDirectory(root, draftId)}/submissions/${submissionFileName(submission)}`
        const written = await writeUniqueJson(
          path,
          JSON.stringify(submission),
          value => assertStoredSubmissionRecord(value, draftId),
          (left, right) => {
            try { return sameSubmission(assertStoredSubmissionRecord(left, draftId), assertStoredSubmissionRecord(right, draftId)) }
            catch { return false }
          }
        )
        const stored = assertStoredSubmissionRecord(written, draftId)
        if (!sameSubmission(stored, submission)) throw new InboxStoreError('storage_readback_failed', '固定提交意图未能读回。')
        return stored
      })
    },
    async readSubmissionOutcome(draftId, serverId, manifestSha256) {
      const id = requireUuid(draftId), server = requireUuid(serverId)
      const scan = await readOutcomeRows(id)
      if (scan.invalid) throw new InboxStoreError('draft_read_only', '本机提交确认状态包含损坏记录。')
      return highestOutcome(scan.rows.filter(row => row.server_id === server && row.manifest_sha256 === manifestSha256))
    },
    async saveSubmissionOutcome(record) {
      const checked = assertStoredOutcome(record, undefined)
      return withNativeWriteLock(async () => {
        const storedDraft = await store.readDraft(checked.draft_id)
        if (!storedDraft) throw new InboxStoreError('draft_not_found', '本机草稿已删除，未保存提交结果。')
        const current = await store.readSubmission(checked.draft_id)
        if (!current || current.sequence !== checked.sequence || current.server_id !== checked.server_id || current.manifest_sha256 !== checked.manifest_sha256) {
          throw new InboxStoreError('submission_conflict', '提交结果与当前固定意图不匹配。')
        }
        if (await store.readReceipt(checked.draft_id, checked.server_id)) throw new InboxStoreError('submission_conflict', '电脑已接收此草稿，不能再记录拒收结果。')
        const path = `${nativeDraftDirectory(root, checked.draft_id)}/outcomes/${outcomeFileName(checked)}`
        const written = await writeUniqueJson(
          path,
          JSON.stringify(checked),
          value => assertStoredOutcome(value, checked.draft_id),
          (left, right) => {
            try { return sameOutcome(assertStoredOutcome(left, checked.draft_id), assertStoredOutcome(right, checked.draft_id)) }
            catch { return false }
          }
        )
        return assertStoredOutcome(written, checked.draft_id)
      })
    },
    async saveReceipt(input) {
      const receipt = assertStoredInboxReceiptRecord(input).receipt
      return withNativeWriteLock(async () => {
        const submission = await store.readSubmission(receipt.draft_id)
        if (!submission || submission.server_id !== receipt.server_id || submission.manifest_sha256 !== receipt.manifest_sha256) {
          throw new InboxStoreError('receipt_conflict', '电脑回执与本机固定提交意图不匹配。')
        }
        const current = await store.readReceipt(receipt.draft_id, receipt.server_id)
        if (current) {
          if (!sameReceipt(current.receipt, receipt)) throw new InboxStoreError('receipt_conflict', '本机已保存另一份电脑回执，原回执未覆盖。')
          return current
        }
        const record: StoredInboxReceiptRecord = { storage_schema_version: 1, saved_at: new Date().toISOString(), receipt }
        const path = `${nativeDraftDirectory(root, receipt.draft_id)}/receipts/${receiptFileName(receipt)}`
        const written = await writeUniqueJson(path, JSON.stringify(record), value => assertStoredInboxReceiptRecord(value, { draftId: receipt.draft_id, serverId: receipt.server_id, manifestSha256: receipt.manifest_sha256, purpose: receipt.purpose }), sameReceiptRecord)
        const saved = assertStoredInboxReceiptRecord(written)
        if (!sameReceipt(saved.receipt, receipt)) throw new InboxStoreError('storage_readback_failed', '电脑回执已收到，但本机读回不一致。')
        return saved
      })
    },
    async readReceipt(draftId, serverId) {
      const id = requireUuid(draftId), server = requireUuid(serverId)
      const scan = await readReceiptRows(id)
      if (scan.invalid) throw new InboxStoreError('draft_read_only', '本机回执含未知或损坏记录，未标记为已接收。')
      const matches = scan.rows.filter(row => row.receipt.server_id === server)
      const unique = new Map(matches.map(row => [`${row.receipt.manifest_sha256}/${row.receipt.receipt_id}`, row]))
      if (unique.size > 1) throw new InboxStoreError('receipt_conflict', '本机存在冲突电脑回执，未标记为已接收。')
      return matches[0] ?? null
    },
    async saveStatus(input) {
      const status = assertStoredInboxStatusRecord(input).status
      return withNativeWriteLock(async () => {
        const receiptRecord = await store.readReceipt(status.receipt.draft_id, status.receipt.server_id)
        if (!receiptRecord || !sameReceipt(receiptRecord.receipt, status.receipt)) throw new InboxStoreError('status_invalid', '处理状态没有对应的本机接收回执。')
        const current = await store.readStatus(status.receipt.draft_id, status.receipt.server_id, status.receipt.manifest_sha256)
        if (current && Date.parse(status.checked_at) < Date.parse(current.status.checked_at)) return current
        const record: StoredInboxStatusRecord = { storage_schema_version: 1, saved_at: new Date().toISOString(), status }
        const suffix = `${status.checked_at.replace(/[^0-9A-Za-z]/g, '-')}-${newStageId()}`
        const path = `${nativeDraftDirectory(root, status.receipt.draft_id)}/statuses/${status.receipt.server_id}-${status.receipt.manifest_sha256}-${suffix}.json`
        const written = await writeUniqueJson(path, JSON.stringify(record), value => assertStoredInboxStatusRecord(value, status.receipt), sameStatusRecord)
        const saved = assertStoredInboxStatusRecord(written, status.receipt)
        if (!sameStatus(saved.status, status)) throw new InboxStoreError('storage_readback_failed', '处理状态已更新，但本机读回不一致。')
        return saved
      })
    },
    async readStatus(draftId, serverId, manifestSha256) {
      const id = requireUuid(draftId), server = requireUuid(serverId)
      const receiptRecord = await store.readReceipt(id, server)
      if (!receiptRecord || receiptRecord.receipt.manifest_sha256 !== manifestSha256) return null
      const scan = await readStatusRows(id, server, manifestSha256, receiptRecord.receipt)
      if (scan.invalid) throw new InboxStoreError('draft_read_only', '本机处理状态含未知或损坏记录。')
      return scan.rows.at(-1) ?? null
    },
    async deleteDraft(input) {
      const record = assertDeletion(input, input.draft_id)
      return withNativeWriteLock(async () => {
        const path = `${nativeDraftDirectory(root, record.draft_id)}/draft.json`
        const draft = await draftPayload(path, record.draft_id)
        const submission = await store.readSubmission(record.draft_id)
        if (submission) {
          const receipt = await store.readReceipt(record.draft_id, submission.server_id)
          const outcome = receipt ? null : await store.readSubmissionOutcome(record.draft_id, submission.server_id, submission.manifest_sha256)
          if (receipt && receipt.receipt.manifest_sha256 !== submission.manifest_sha256) {
            throw new InboxStoreError('receipt_conflict', '本机接收回执与当前固定意图不匹配，未删除原图。')
          }
          if (!receipt && (!outcome || outcome.sequence !== submission.sequence)) throw new InboxStoreError('draft_read_only', '提交结果尚未确认，不能删除本机原图。')
        }
        await saveTombstone(record)
        try { await filesystem.rmdir({ path: nativeDraftDirectory(root, record.draft_id), directory, recursive: true }) }
        catch { /* The tombstone hides an interrupted local cleanup; no remote data is affected. */ }
        // Keep the tombstone as the local deletion commit point.
        void draft
      })
    }
  }

  return store
}

export function createIndexedDbInboxStore(options: { databaseName?: string } = {}): InboxStore {
  const databaseName = options.databaseName ?? INBOX_DATABASE_NAME
  let databasePromise: Promise<IDBDatabase> | null = null

  function openDatabase(): Promise<IDBDatabase> {
    if (databasePromise) return databasePromise
    const opening = new Promise<IDBDatabase>((resolve, reject) => {
      const request = indexedDB.open(databaseName, INBOX_DATABASE_VERSION)
      request.onupgradeneeded = () => {
        const database = request.result
        for (const name of [INBOX_DRAFT_STORE, INBOX_ASSET_STORE, INBOX_SUBMISSION_STORE, INBOX_OUTCOME_STORE, INBOX_RECEIPT_STORE, INBOX_STATUS_STORE, INBOX_DELETION_STORE]) {
          if (!database.objectStoreNames.contains(name)) database.createObjectStore(name)
        }
      }
      request.onsuccess = () => resolve(request.result)
      request.onerror = () => reject(storageUnavailable())
      request.onblocked = () => reject(storageUnavailable())
    })
    databasePromise = opening.catch(error => { databasePromise = null; throw error })
    return databasePromise
  }

  function readOne(storeName: string, key: string): Promise<unknown> {
    return openDatabase().then(database => new Promise((resolve, reject) => {
      let transaction: IDBTransaction
      try { transaction = database.transaction(storeName, 'readonly') }
      catch { reject(storageUnavailable()); return }
      const request = transaction.objectStore(storeName).get(key)
      request.onsuccess = () => resolve(request.result)
      request.onerror = () => reject(storageUnavailable())
      transaction.onerror = () => reject(storageUnavailable())
      transaction.onabort = () => reject(storageUnavailable())
    }))
  }

  function readPrefix(storeName: string, prefix: string): Promise<RawRow[]> {
    return openDatabase().then(database => new Promise((resolve, reject) => {
      let transaction: IDBTransaction
      try { transaction = database.transaction(storeName, 'readonly') }
      catch { reject(storageUnavailable()); return }
      const rows: RawRow[] = []
      const request = transaction.objectStore(storeName).openCursor(IDBKeyRange.bound(prefix, `${prefix}\uffff`))
      request.onsuccess = () => {
        const cursor = request.result
        if (!cursor) return
        if (typeof cursor.key === 'string') rows.push({ key: cursor.key, value: cursor.value })
        cursor.continue()
      }
      request.onerror = () => reject(storageUnavailable())
      transaction.oncomplete = () => resolve(rows)
      transaction.onerror = () => reject(storageUnavailable())
      transaction.onabort = () => reject(storageUnavailable())
    }))
  }

  function readAll(storeName: string): Promise<RawRow[]> {
    return openDatabase().then(database => new Promise((resolve, reject) => {
      let transaction: IDBTransaction
      try { transaction = database.transaction(storeName, 'readonly') }
      catch { reject(storageUnavailable()); return }
      const rows: RawRow[] = []
      const request = transaction.objectStore(storeName).openCursor()
      request.onsuccess = () => {
        const cursor = request.result
        if (!cursor) return
        if (typeof cursor.key === 'string') rows.push({ key: cursor.key, value: cursor.value })
        cursor.continue()
      }
      request.onerror = () => reject(storageUnavailable())
      transaction.oncomplete = () => resolve(rows)
      transaction.onerror = () => reject(storageUnavailable())
      transaction.onabort = () => reject(storageUnavailable())
    }))
  }

  async function draftRecord(draftId: string): Promise<StoredDraftRecord | null> {
    const id = requireUuid(draftId)
    if (await readOne(INBOX_DELETION_STORE, id) !== undefined) return null
    const raw = await readOne(INBOX_DRAFT_STORE, id)
    if (raw === undefined) return null
    try { return assertStoredDraftRecord(raw, id).record }
    catch (error) { throw mapRecordError(error, '本机草稿不可读取，已保留原记录。') }
  }

  async function readDraftPayload(draftId: string): Promise<Draft | null> {
    const id = requireUuid(draftId)
    if (await readOne(INBOX_DELETION_STORE, id) !== undefined) return null
    const raw = await readOne(INBOX_DRAFT_STORE, id)
    if (raw === undefined) return null
    try { return assertStoredDraftRecord(raw, id).draft }
    catch (error) { throw mapRecordError(error, '本机草稿不可读取，已保留原记录。') }
  }

  async function readAssetBlob(draft: Draft, assetId: string): Promise<Blob> {
    const meta = draft.images.find(image => image.asset_id === assetId)
    if (!meta) throw new InboxStoreError('draft_not_found', '找不到这张本机图片。')
    const raw = await readOne(INBOX_ASSET_STORE, assetKey(draft.draft_id, assetId))
    let record: RawStoredAsset
    try { record = assertAssetRecord(raw, draft.draft_id, meta) }
    catch { throw new InboxStoreError('asset_invalid', '本机原图缺失或记录不匹配，草稿仍保留。') }
    if (record.data.size !== meta.byte_size) throw new InboxStoreError('asset_invalid', '本机原图大小不符，草稿仍保留。')
    return record.data
  }

  async function readAssetBytes(draft: Draft, assetId: string): Promise<Uint8Array> {
    const meta = draft.images.find(image => image.asset_id === assetId)
    if (!meta) throw new InboxStoreError('draft_not_found', '找不到这张本机图片。')
    const blob = await readAssetBlob(draft, assetId)
    try {
      const bytes = new Uint8Array(await blob.arrayBuffer())
      assertAssetBytes(meta, bytes)
      return bytes
    } catch (error) {
      if (error instanceof InboxStoreError) throw error
      throw new InboxStoreError('asset_invalid', '本机原图摘要或格式不匹配，草稿仍保留。')
    }
  }

  async function buildView(draft: Draft): Promise<{ view: DraftView; invalidAuxiliary: boolean }> {
    let warning: string | null = null
    let readOnly = false
    for (const image of draft.images) {
      try {
        const raw = await readOne(INBOX_ASSET_STORE, assetKey(draft.draft_id, image.asset_id))
        const asset = assertAssetRecord(raw, draft.draft_id, image)
        if (asset.data.size !== image.byte_size) { readOnly = true; warning ||= '本机原图大小不匹配，已暂停提交。' }
      } catch { readOnly = true; warning ||= '本机原图缺失或不可读，草稿仍保留。' }
    }
    let invalidAuxiliary = false
    let submissionRows: StoredSubmissionRecord[] = []
    let submissionPresent = false
    try {
      const rawRows = await readPrefix(INBOX_SUBMISSION_STORE, `${draft.draft_id}/`)
      submissionPresent = rawRows.length > 0
      for (const row of rawRows) {
        try {
          const value = assertStoredSubmissionRecord(row.value, draft.draft_id)
          if (submissionKey(value) !== row.key) throw new Error()
          submissionRows.push(value)
        } catch { invalidAuxiliary = true }
      }
      submissionRows.sort((left, right) => left.sequence - right.sequence)
      if (submissionRows.some((item, index) => item.sequence !== index + 1) || new Set(submissionRows.map(item => item.server_id)).size > 1) invalidAuxiliary = true
    } catch { invalidAuxiliary = true; submissionPresent = true }
    let submission: SubmissionManifest | null = null
    const latest = submissionRows.at(-1) ?? null
    if (latest) {
      try { submission = assertManifestForDraft(JSON.parse(latest.manifest_json) as unknown, draft, latest.server_id) }
      catch { invalidAuxiliary = true }
    }
    let staleOutcome: StoredInboxSubmissionOutcomeRecord | null = null
    if (latest) {
      try {
        const rows = await readPrefix(INBOX_OUTCOME_STORE, `${draft.draft_id}/`)
        const matching: Array<StoredInboxSubmissionOutcomeRecord & { draft_id: string }> = []
        for (const row of rows) {
          const value = assertStoredOutcome(row.value, draft.draft_id)
          if (outcomeKey(value) !== row.key) throw new Error()
          if (value.sequence === latest.sequence && value.server_id === latest.server_id && value.manifest_sha256 === latest.manifest_sha256) matching.push(value)
        }
        staleOutcome = highestOutcome(matching)
      } catch { invalidAuxiliary = true }
    }
    if (invalidAuxiliary) { readOnly = true; warning ||= '本机提交意图含未知或损坏记录，已保留原图并暂停修改。' }

    let receipt: InboxReceipt | null = null
    let status: DraftView['status'] = null
    if (latest) {
      try {
        const rawRows = await readPrefix(INBOX_RECEIPT_STORE, `${draft.draft_id}/`)
        const candidates: StoredInboxReceiptRecord[] = []
        for (const row of rawRows) {
          try {
            const value = assertStoredInboxReceiptRecord(row.value, { draftId: draft.draft_id })
            if (receiptKey(value.receipt) !== row.key) throw new Error()
            if (value.receipt.server_id === latest.server_id) candidates.push(value)
          } catch { invalidAuxiliary = true }
        }
        const unique = new Map(candidates.map(value => [`${value.receipt.manifest_sha256}/${value.receipt.receipt_id}`, value]))
        if (unique.size > 1 || candidates.some(value => value.receipt.manifest_sha256 !== latest.manifest_sha256)) {
          invalidAuxiliary = true
        } else {
          const candidate = candidates.find(value => value.receipt.manifest_sha256 === latest.manifest_sha256)
          if (candidate && submission) receipt = assertInboxReceipt(candidate.receipt, {
            draftId: draft.draft_id,
            serverId: latest.server_id,
            manifestSha256: latest.manifest_sha256,
            purpose: submission.purpose
          })
        }
      } catch { invalidAuxiliary = true }
      if (invalidAuxiliary) { readOnly = true; warning ||= '本机收到未知或不匹配回执，未标记为已接收。' }
      if (receipt) {
        try {
          const rawRows = await readPrefix(INBOX_STATUS_STORE, `${draft.draft_id}/${receipt.server_id}/${receipt.manifest_sha256}/`)
          const rows: StoredInboxStatusRecord[] = []
          for (const row of rawRows) {
            try {
              const value = assertStoredInboxStatusRecord(row.value, receipt)
              if (statusKey(value) !== row.key) throw new Error()
              rows.push(value)
            } catch { invalidAuxiliary = true }
          }
          rows.sort((left, right) => Date.parse(left.status.checked_at) - Date.parse(right.status.checked_at) || left.saved_at.localeCompare(right.saved_at))
          status = rows.at(-1)?.status ?? null
        } catch { invalidAuxiliary = true }
        if (invalidAuxiliary) { readOnly = true; warning ||= '本机处理状态有损坏记录，已保留有效回执。' }
      }
    }
    if (staleOutcome && !receipt && !invalidAuxiliary) warning ||= '电脑已确认该提交未接收，可重新读取目标后另选。'
    return {
      view: {
        draft,
        receipt,
        status,
        submission,
        submission_outcome: receipt || invalidAuxiliary ? null : staleOutcome?.resolution ?? null,
        delivery: receipt ? 'received' : submissionPresent ? 'unconfirmed' : 'local',
        read_only: readOnly,
        warning
      },
      invalidAuxiliary
    }
  }

  async function composeList(): Promise<InboxDraftScanResult & { invalidAuxiliary: number }> {
    const rows = await readAll(INBOX_DRAFT_STORE)
    const tombstones = await readAll(INBOX_DELETION_STORE)
    const deleted = new Set<string>()
    let invalidCount = 0
    for (const row of tombstones) {
      try { const id = requireUuid(row.key); assertDeletion(row.value, id); deleted.add(id) }
      catch { invalidCount += 1 }
    }
    const drafts: DraftView[] = []
    let invalidAuxiliary = 0
    for (const row of rows) {
      try {
        const id = requireUuid(row.key)
        if (deleted.has(id)) continue
        const checked = assertStoredDraftRecord(row.value, id)
        const built = await buildView(checked.draft)
        drafts.push(built.view)
        if (built.invalidAuxiliary) { invalidCount += 1; invalidAuxiliary += 1 }
      } catch { invalidCount += 1 }
    }
    drafts.sort((left, right) => Date.parse(right.draft.created_at) - Date.parse(left.draft.created_at) || left.draft.draft_id.localeCompare(right.draft.draft_id))
    return { drafts, invalid_count: invalidCount, invalidAuxiliary }
  }

  async function validateAssets(draft: Draft, assets: ReadonlyMap<string, Blob>): Promise<void> {
    if (assets.size !== draft.images.length || draft.images.some(image => !assets.has(image.asset_id))) throw new InboxStoreError('asset_invalid', '图片字节与草稿清单不匹配。')
    for (const image of draft.images) {
      const blob = assets.get(image.asset_id)
      if (!blob) throw new InboxStoreError('asset_invalid', '草稿图片字节缺失。')
      await validateBlob(image, blob)
    }
  }

  async function scanStore<T>(
    storeName: string,
    parse: (value: unknown, key: string) => T | null,
    budget?: PersonalBackupExportBudget
  ): Promise<T[]> {
    const database = await openDatabase()
    return new Promise((resolve, reject) => {
      let transaction: IDBTransaction
      try { transaction = database.transaction(storeName, 'readonly') }
      catch (error) { reject(storageUnavailable()); return }
      const rows: T[] = []
      let failure: Error | null = null
      const request = transaction.objectStore(storeName).openCursor()
      request.onsuccess = () => {
        const cursor = request.result
        if (!cursor || failure) return
        try {
          if (typeof cursor.key !== 'string') throw new InboxStoreError('draft_read_only', '本机收件箱包含未知索引，无法安全导出完整备份。')
          const row = parse(cursor.value, cursor.key)
          if (row !== null) {
            if (budget) chargeBackupRecord(budget, row)
            rows.push(row)
          }
          if (rows.length > 10_000) throw new BackupValidationError('record_limit', '收件箱历史超过10000条备份上限')
          cursor.continue()
        } catch (error) {
          failure = error instanceof Error ? error : new InboxStoreError('draft_read_only', '本机收件箱无法安全导出。')
          transaction.abort()
        }
      }
      request.onerror = () => { failure = storageUnavailable(); transaction.abort() }
      transaction.oncomplete = () => resolve(rows)
      transaction.onerror = () => reject(failure || storageUnavailable())
      transaction.onabort = () => reject(failure || storageUnavailable())
    })
  }

  async function strictExportAll(budget: PersonalBackupExportBudget): Promise<InboxPortableRecords> {
    const deletions = await scanStore(INBOX_DELETION_STORE, (raw, key) => {
      const record = assertInboxDeletionRecord(raw, requireUuid(key))
      if (key !== record.draft_id) throw new InboxStoreError('draft_read_only', '草稿删除索引与记录内容不匹配。')
      return record
    }, budget)
    const deletedIds = new Set(deletions.map(item => item.draft_id))
    const drafts = await scanStore(INBOX_DRAFT_STORE, (raw, key) => {
      const id = requireUuid(key)
      if (deletedIds.has(id)) throw new InboxStoreError('draft_read_only', '已删除草稿仍有有效元数据，无法安全导出。')
      const record = assertStoredDraftRecord(raw, id).record
      if (key !== id) throw new InboxStoreError('draft_read_only', '草稿索引与记录内容不匹配。')
      return record
    }, budget)
    if (drafts.length > 100) throw new BackupValidationError('record_limit', '有效草稿数超过100份备份上限')
    const draftModels = new Map<string, Draft>(drafts.map(record => {
      const checked = assertStoredDraftRecord(record)
      return [checked.draft.draft_id, checked.draft]
    }))
    let totalImageBytes = 0
    for (const draft of draftModels.values()) for (const image of draft.images) totalImageBytes += image.byte_size
    if (!Number.isSafeInteger(totalImageBytes) || budget.original_image_bytes + totalImageBytes > 32 * 1024 * 1024) {
      throw new BackupValidationError('images_too_large', '收件箱原图总量超过32 MiB备份上限；未删除或截取任何原图')
    }
    const expectedAssets = new Map<string, { draft: Draft; meta: Draft['images'][number] }>()
    for (const draft of draftModels.values()) for (const meta of draft.images) {
      preflightBackupImage(budget, meta.byte_size)
      expectedAssets.set(assetKey(draft.draft_id, meta.asset_id), { draft, meta })
    }
    const rawAssets = await scanStore(INBOX_ASSET_STORE, (raw, key) => {
      if (!raw || typeof raw !== 'object' || Array.isArray(raw)) throw new InboxStoreError('asset_invalid', '本机原图记录无效。')
      const value = raw as Record<string, unknown>
      const draftId = requireUuid(value.draft_id)
      const assetId = requireUuid(value.asset_id)
      if (deletedIds.has(draftId)) return null
      const expected = expectedAssets.get(key)
      if (!expected || key !== assetKey(draftId, assetId)) throw new InboxStoreError('asset_invalid', '本机存在孤儿图片或未知索引，整份备份已拒绝。')
      const record = assertAssetRecord(raw, draftId, expected.meta)
      if (record.data.size !== expected.meta.byte_size) throw new InboxStoreError('asset_invalid', '本机原图大小不符，整份备份已拒绝。')
      expectedAssets.delete(key)
      return { draftId, assetId, meta: expected.meta, blob: record.data }
    })
    if (expectedAssets.size > 0) throw new InboxStoreError('asset_invalid', '本机草稿缺少原图，整份备份已拒绝。')
    const assets: InboxPortableRecords['assets'] = []
    for (const asset of rawAssets) {
      const bytes = new Uint8Array(await asset.blob.arrayBuffer())
      assertAssetBytes(asset.meta, bytes)
      assets.push({ draft_id: asset.draftId, asset_id: asset.assetId, bytes })
    }

    const submissions = await scanStore(INBOX_SUBMISSION_STORE, (raw, key) => {
      if (!raw || typeof raw !== 'object' || Array.isArray(raw)) throw new InboxStoreError('draft_read_only', '本机提交意图记录无效。')
      const source = raw as Record<string, unknown>
      const id = requireUuid(JSON.parse(String(source.manifest_json)).draft_id)
      if (deletedIds.has(id)) return null
      if (!draftModels.has(id)) throw new InboxStoreError('draft_read_only', '提交意图没有对应草稿。')
      const record = assertStoredSubmissionRecord(raw, id)
      if (submissionKey(record) !== key) throw new InboxStoreError('draft_read_only', '提交意图索引与记录内容不匹配。')
      return record
    }, budget)
    const outcomes = await scanStore(INBOX_OUTCOME_STORE, (raw, key) => {
      const value = raw as StoredInboxSubmissionOutcomeRecord
      const id = requireUuid(value?.draft_id)
      if (deletedIds.has(id)) return null
      const record = assertStoredInboxSubmissionOutcomeRecord(raw, id)
      if (outcomeKey(record) !== key) throw new InboxStoreError('draft_read_only', '提交结果索引与记录内容不匹配。')
      return record
    }, budget)
    const receipts = await scanStore(INBOX_RECEIPT_STORE, (raw, key) => {
      const value = raw as StoredInboxReceiptRecord
      const id = requireUuid(value?.receipt?.draft_id)
      if (deletedIds.has(id)) return null
      const record = assertStoredInboxReceiptRecord(raw, { draftId: id })
      if (!draftModels.has(id) || receiptKey(record.receipt) !== key) throw new InboxStoreError('draft_read_only', '接收回执没有对应草稿或索引不匹配。')
      return record
    }, budget)
    const statuses = await scanStore(INBOX_STATUS_STORE, (raw, key) => {
      const value = raw as StoredInboxStatusRecord
      const id = requireUuid(value?.status?.receipt?.draft_id)
      if (deletedIds.has(id)) return null
      const record = assertStoredInboxStatusRecord(raw)
      if (!draftModels.has(id) || statusKey(record) !== key) throw new InboxStoreError('draft_read_only', '处理状态没有对应草稿或索引不匹配。')
      return record
    }, budget)
    return {
      drafts: drafts.sort((a, b) => assertStoredDraftRecord(a).draft.draft_id.localeCompare(assertStoredDraftRecord(b).draft.draft_id)),
      assets: assets.sort((a, b) => `${a.draft_id}/${a.asset_id}`.localeCompare(`${b.draft_id}/${b.asset_id}`)),
      submissions: submissions.sort((a, b) => JSON.parse(a.manifest_json).draft_id.localeCompare(JSON.parse(b.manifest_json).draft_id) || a.sequence - b.sequence),
      outcomes: outcomes.sort((a, b) => a.draft_id.localeCompare(b.draft_id) || a.sequence - b.sequence || a.resolution.localeCompare(b.resolution)),
      receipts: receipts.sort((a, b) => a.receipt.draft_id.localeCompare(b.receipt.draft_id)),
      statuses: statuses.sort((a, b) => a.status.receipt.draft_id.localeCompare(b.status.receipt.draft_id) || a.status.checked_at.localeCompare(b.status.checked_at)),
      deletions: deletions.sort((a, b) => a.draft_id.localeCompare(b.draft_id))
    }
  }

  async function restoreIdbValue<T>(storeName: string, key: string, input: T, parse: (value: unknown) => T, same: (left: T, right: T) => boolean): Promise<T> {
    const record = parse(input)
    const database = await openDatabase()
    await new Promise<void>((resolve, reject) => {
      let transaction: IDBTransaction
      try { transaction = database.transaction(storeName, 'readwrite') }
      catch { reject(storageUnavailable()); return }
      const objectStore = transaction.objectStore(storeName)
      const request = objectStore.get(key)
      let failure: Error | null = null
      request.onsuccess = () => {
        if (request.result !== undefined) {
          try {
            const existing = parse(request.result)
            if (!same(existing, record)) throw new InboxStoreError('submission_conflict', '同一身份已有不同本机记录，原内容未覆盖。')
          } catch (error) { failure = asStoreError(error); transaction.abort() }
          return
        }
        try { objectStore.add(record, key) }
        catch (error) { failure = asStoreError(error); transaction.abort() }
      }
      request.onerror = () => { failure = storageUnavailable(); transaction.abort() }
      transaction.oncomplete = () => resolve()
      transaction.onerror = () => reject(failure || storageUnavailable())
      transaction.onabort = () => reject(failure || storageUnavailable())
    })
    const readBack = parse(await readOne(storeName, key))
    if (!same(readBack, record)) throw new InboxStoreError('storage_readback_failed', '恢复记录提交后读回不一致。')
    return readBack
  }

  async function submissionRowsForRestore(draftId: string): Promise<StoredSubmissionRecord[]> {
    const rows = await readPrefix(INBOX_SUBMISSION_STORE, `${draftId}/`)
    const parsed: StoredSubmissionRecord[] = []
    for (const row of rows) {
      const record = assertStoredSubmissionRecord(row.value, draftId)
      if (submissionKey(record) !== row.key) throw new InboxStoreError('draft_read_only', '本机提交意图索引不匹配。')
      parsed.push(record)
    }
    parsed.sort((left, right) => left.sequence - right.sequence)
    if (parsed.some((item, index) => item.sequence !== index + 1) || new Set(parsed.map(item => item.server_id)).size > 1) throw new InboxStoreError('draft_read_only', '本机提交意图序号或电脑绑定冲突。')
    return parsed
  }

  async function restoreDraftIdb(input: StoredDraftRecord, imageBytes: ReadonlyMap<string, Uint8Array>, permit: BackupRestorePermit): Promise<StoredDraftRecord> {
    const checked = assertStoredDraftRecord(input)
    const draft = checked.draft
    const targetKey = inboxDraftRestoreTargetKey(draft.draft_id)
    if (permit.target_key !== targetKey || !await permit.isCurrent()) throw new InboxStoreError('submission_conflict', '当前草稿恢复目标未获允许。')
    if (imageBytes.size !== draft.images.length || draft.images.some(meta => !imageBytes.has(meta.asset_id))) throw new InboxStoreError('asset_invalid', '恢复图片与草稿清单不完全匹配。')
    const blobs = new Map<string, Blob>()
    for (const meta of draft.images) {
      const bytes = imageBytes.get(meta.asset_id)
      if (!bytes) throw new InboxStoreError('asset_invalid', '恢复草稿缺少原图字节。')
      assertAssetBytes(meta, bytes)
      const copy = bytes.slice()
      blobs.set(meta.asset_id, new Blob([copy.buffer as ArrayBuffer], { type: meta.mime_type }))
    }
    const current = await draftRecord(draft.draft_id)
    if (current && !sameStoredDraftRecord(current, checked.record)) throw new InboxStoreError('draft_conflict', '已有同身份草稿内容不同，未覆盖。')
    if (await readOne(INBOX_DELETION_STORE, draft.draft_id) !== undefined) throw new InboxStoreError('draft_conflict', '同身份草稿已有删除标记，拒绝复活。')
    const missingAssets: typeof draft.images = []
    for (const meta of draft.images) {
      const raw = await readOne(INBOX_ASSET_STORE, assetKey(draft.draft_id, meta.asset_id))
      if (raw === undefined) { missingAssets.push(meta); continue }
      const record = assertAssetRecord(raw, draft.draft_id, meta)
      const stored = new Uint8Array(await record.data.arrayBuffer())
      assertAssetBytes(meta, stored)
      const equal = bytesEqual(stored, imageBytes.get(meta.asset_id)!)
      stored.fill(0)
      if (!equal) throw new InboxStoreError('asset_invalid', '已有草稿原图与待恢复内容不同。')
    }
    if (current && missingAssets.length === 0) return checked.record
    if (!current && (await readPrefix(INBOX_ASSET_STORE, `${draft.draft_id}/`)).length > 0) {
      throw new InboxStoreError('draft_conflict', '同身份存在无法归属的草稿图片，拒绝覆盖。')
    }
    const database = await openDatabase()
    await new Promise<void>((resolve, reject) => {
      let transaction: IDBTransaction
      try { transaction = database.transaction([INBOX_DRAFT_STORE, INBOX_ASSET_STORE, INBOX_DELETION_STORE], 'readwrite') }
      catch { reject(storageUnavailable()); return }
      const draftStore = transaction.objectStore(INBOX_DRAFT_STORE)
      const assetStore = transaction.objectStore(INBOX_ASSET_STORE)
      const deletionStore = transaction.objectStore(INBOX_DELETION_STORE)
      const draftRequest = draftStore.get(draft.draft_id)
      const deletionRequest = deletionStore.get(draft.draft_id)
      let draftChecked = false
      let deletionChecked = false
      let failure: Error | null = null
      const addRecords = () => {
        if (!draftChecked || !deletionChecked || failure) return
        try {
          if (draftRequest.result !== undefined) {
            const existing = assertStoredDraftRecord(draftRequest.result, draft.draft_id).record
            if (!sameStoredDraftRecord(existing, checked.record)) throw new InboxStoreError('draft_conflict', '草稿恢复期间出现不同同身份资料，未覆盖。')
          }
          if (deletionRequest.result !== undefined) throw new InboxStoreError('draft_conflict', '草稿恢复期间出现删除标记，拒绝复活。')
          if (draftRequest.result === undefined) draftStore.add(checked.record, draft.draft_id)
          for (const meta of (current ? missingAssets : draft.images)) {
            const blob = blobs.get(meta.asset_id)!
            const assetRecord: RawStoredAsset = { storage_schema_version: 1, draft_id: draft.draft_id, asset_id: meta.asset_id, sha256: meta.sha256, byte_size: meta.byte_size, mime_type: meta.mime_type, data: blob }
            const key = assetKey(draft.draft_id, meta.asset_id)
            const assetRequest = assetStore.get(key)
            assetRequest.onsuccess = () => {
              if (assetRequest.result === undefined) {
                try { assetStore.add(assetRecord, key) }
                catch (error) { failure = asStoreError(error); transaction.abort() }
              } else {
                try {
                  const existing = assertAssetRecord(assetRequest.result, draft.draft_id, meta)
                  if (existing.data.size !== meta.byte_size) throw new InboxStoreError('asset_invalid', '恢复期间已有图片大小冲突。')
                } catch (error) { failure = asStoreError(error); transaction.abort() }
              }
            }
            assetRequest.onerror = () => { failure = storageUnavailable(); transaction.abort() }
          }
        } catch (error) { failure = asStoreError(error); transaction.abort() }
      }
      draftRequest.onsuccess = () => { draftChecked = true; addRecords() }
      deletionRequest.onsuccess = () => { deletionChecked = true; addRecords() }
      draftRequest.onerror = () => { failure = storageUnavailable(); transaction.abort() }
      deletionRequest.onerror = () => { failure = storageUnavailable(); transaction.abort() }
      transaction.oncomplete = () => resolve()
      transaction.onerror = () => reject(failure || storageUnavailable())
      transaction.onabort = () => reject(failure || storageUnavailable())
    })
    const readBack = await draftRecord(draft.draft_id)
    if (!readBack || !sameStoredDraftRecord(readBack, checked.record)) throw new InboxStoreError('storage_readback_failed', '恢复草稿元数据未能完整读回。')
    for (const meta of draft.images) {
      const read = await readAssetBytes(draft, meta.asset_id)
      const equal = bytesEqual(read, imageBytes.get(meta.asset_id)!)
      read.fill(0)
      if (!equal) throw new InboxStoreError('storage_readback_failed', '恢复草稿原图未能逐字节读回。')
    }
    return checked.record
  }

  const store: InboxStore = {
    async exportAll(budget = createBackupExportBudget()) { return strictExportAll(budget) },
    async restoreDraft(record, assets, permit) { return restoreDraftIdb(record, assets, permit) },
    async restoreSubmission(input, permit) {
      const manifest = JSON.parse(input.manifest_json) as { draft_id?: unknown }
      const draftId = requireUuid(manifest.draft_id)
      const record = assertStoredSubmissionRecord(input, draftId)
      const targetKey = inboxSubmissionRestoreTargetKey(record)
      if (permit.target_key !== targetKey || !await permit.isCurrent()) throw new InboxStoreError('submission_conflict', '当前固定提交恢复目标未获允许。')
      if (!await draftRecord(draftId)) throw new InboxStoreError('draft_not_found', '恢复固定提交意图前找不到草稿。')
      const rows = await submissionRowsForRestore(draftId)
      const current = rows.find(item => item.sequence === record.sequence)
      if (current && !sameStoredSubmissionRecord(current, record)) throw new InboxStoreError('submission_conflict', '同序号已有不同固定提交意图，未覆盖。')
      if (!current && record.sequence !== rows.length + 1) throw new InboxStoreError('submission_conflict', '固定提交历史不连续，拒绝恢复。')
      return restoreIdbValue(INBOX_SUBMISSION_STORE, submissionKey(record), record,
        value => assertStoredSubmissionRecord(value, draftId), sameStoredSubmissionRecord)
    },
    async restoreOutcome(input, permit) {
      const record = assertStoredInboxSubmissionOutcomeRecord(input)
      const targetKey = inboxOutcomeRestoreTargetKey(record)
      if (permit.target_key !== targetKey || !await permit.isCurrent()) throw new InboxStoreError('submission_conflict', '当前提交结果恢复目标未获允许。')
      if (!await draftRecord(record.draft_id)) throw new InboxStoreError('draft_not_found', '恢复提交结果前找不到草稿。')
      const submissions = await submissionRowsForRestore(record.draft_id)
      if (!submissions.some(item => item.sequence === record.sequence && item.server_id === record.server_id && item.manifest_sha256 === record.manifest_sha256)) {
        throw new InboxStoreError('submission_conflict', '提交结果没有对应的固定意图，未写入。')
      }
      return restoreIdbValue(INBOX_OUTCOME_STORE, outcomeKey(record), record,
        value => assertStoredInboxSubmissionOutcomeRecord(value, record.draft_id), sameStoredOutcomeRecord)
    },
    async restoreReceipt(input, permit) {
      const checked = assertStoredInboxReceiptRecord(input)
      const receipt = checked.receipt
      const targetKey = inboxReceiptRestoreTargetKey(checked)
      if (permit.target_key !== targetKey || !await permit.isCurrent()) throw new InboxStoreError('receipt_conflict', '当前接收回执恢复目标未获允许。')
      if (!await draftRecord(receipt.draft_id)) throw new InboxStoreError('draft_not_found', '恢复接收回执前找不到草稿。')
      const submissions = await submissionRowsForRestore(receipt.draft_id)
      if (!submissions.some(item => item.server_id === receipt.server_id && item.manifest_sha256 === receipt.manifest_sha256)) {
        throw new InboxStoreError('receipt_conflict', '接收回执没有对应的固定提交意图，未写入。')
      }
      return restoreIdbValue(INBOX_RECEIPT_STORE, receiptKey(receipt), checked,
        value => assertStoredInboxReceiptRecord(value, { draftId: receipt.draft_id, serverId: receipt.server_id, manifestSha256: receipt.manifest_sha256, purpose: receipt.purpose }), sameStoredInboxReceiptRecord)
    },
    async restoreStatus(input, permit) {
      const checked = assertStoredInboxStatusRecord(input)
      const status = checked.status
      const targetKey = inboxStatusRestoreTargetKey(checked)
      if (permit.target_key !== targetKey || !await permit.isCurrent()) throw new InboxStoreError('status_invalid', '当前处理状态恢复目标未获允许。')
      const receipt = await store.readReceipt(status.receipt.draft_id, status.receipt.server_id)
      if (!receipt || !sameReceipt(receipt.receipt, status.receipt)) throw new InboxStoreError('status_invalid', '恢复处理状态前找不到对应回执。')
      return restoreIdbValue(INBOX_STATUS_STORE, statusKey(checked), checked,
        value => assertStoredInboxStatusRecord(value, status.receipt), sameStoredInboxStatusRecord)
    },
    async restoreDeletion(input, permit) {
      const record = assertInboxDeletionRecord(input)
      const targetKey = inboxDeletionRestoreTargetKey(record)
      if (permit.target_key !== targetKey || !await permit.isCurrent()) throw new InboxStoreError('draft_conflict', '当前删除标记恢复目标未获允许。')
      if (await draftRecord(record.draft_id)) throw new InboxStoreError('draft_conflict', '同身份存在有效草稿，不能恢复删除标记。')
      const hasAssets = (await readPrefix(INBOX_ASSET_STORE, `${record.draft_id}/`)).length > 0
      const hasSubmissions = (await readPrefix(INBOX_SUBMISSION_STORE, `${record.draft_id}/`)).length > 0
      if (hasAssets || hasSubmissions) throw new InboxStoreError('draft_read_only', '已删除草稿仍有残留记录，拒绝覆盖。')
      return restoreIdbValue(INBOX_DELETION_STORE, record.draft_id, record,
        value => assertInboxDeletionRecord(value, record.draft_id), sameDeletionRecord)
    },
    async createDraft(input, assets) {
      const draft = assertDraft(input)
      await validateAssets(draft, assets)
      const record: StoredDraftRecord = {
        storage_schema_version: 1,
        saved_at: new Date().toISOString(),
        wire: createDraftWire(draft)
      }
      const database = await openDatabase()
      await new Promise<void>((resolve, reject) => {
        const transaction = database.transaction([INBOX_DRAFT_STORE, INBOX_ASSET_STORE, INBOX_DELETION_STORE], 'readwrite')
        const draftStore = transaction.objectStore(INBOX_DRAFT_STORE)
        const assetStore = transaction.objectStore(INBOX_ASSET_STORE)
        const deletionStore = transaction.objectStore(INBOX_DELETION_STORE)
        const draftRows: StoredDraftRecord[] = []
        const deletionIds = new Set<string>()
        let assetBytes = 0
        let finished = 0
        let failure: Error | null = null
        const checkReady = () => {
          finished += 1
          if (finished !== 3 || failure) return
          try {
            for (const row of draftRows) assertStoredDraftRecord(row)
            if (draftRows.some(row => assertStoredDraftRecord(row).draft.draft_id === draft.draft_id) || deletionIds.has(draft.draft_id)) throw conflict('本机已有相同草稿身份，未覆盖原文件。')
            if (draftRows.length >= 100) throw new InboxStoreError('quota_exceeded', '本机最多保存100份未删除草稿。')
            const proposedBytes = draft.images.reduce((sum, image) => sum + image.byte_size, 0)
            if (assetBytes + proposedBytes > 512 * 1024 * 1024) throw new InboxStoreError('quota_exceeded', '本机收件箱空间达到512 MiB上限，请先明确删除旧草稿。')
            draftStore.add(record, draft.draft_id)
            for (const image of draft.images) {
              const blob = assets.get(image.asset_id)
              if (!blob) throw new InboxStoreError('asset_invalid', '草稿图片字节缺失。')
              const asset: RawStoredAsset = { storage_schema_version: 1, draft_id: draft.draft_id, asset_id: image.asset_id, sha256: image.sha256, byte_size: image.byte_size, mime_type: image.mime_type, data: blob }
              assetStore.add(asset, assetKey(draft.draft_id, image.asset_id))
            }
          } catch (error) {
            failure = asStoreError(error)
            transaction.abort()
          }
        }
        const draftCursor = draftStore.openCursor()
        draftCursor.onsuccess = () => {
          const cursor = draftCursor.result
          if (!cursor) { checkReady(); return }
          try { assertStoredDraftRecord(cursor.value); draftRows.push(cursor.value as StoredDraftRecord) }
          catch { failure = new InboxStoreError('draft_read_only', '本机存在未知或损坏草稿，已暂停新增。'); transaction.abort(); return }
          cursor.continue()
        }
        draftCursor.onerror = () => { failure = storageUnavailable(); transaction.abort() }
        const deletionCursor = deletionStore.openCursor()
        deletionCursor.onsuccess = () => {
          const cursor = deletionCursor.result
          if (!cursor) { checkReady(); return }
          try { const id = requireUuid(cursor.key); assertDeletion(cursor.value, id); deletionIds.add(id) }
          catch { failure = new InboxStoreError('draft_read_only', '本机存在未知删除记录，已暂停新增。'); transaction.abort(); return }
          cursor.continue()
        }
        deletionCursor.onerror = () => { failure = storageUnavailable(); transaction.abort() }
        const assetCursor = assetStore.openCursor()
        assetCursor.onsuccess = () => {
          const cursor = assetCursor.result
          if (!cursor) { checkReady(); return }
          try { assetBytes += assetDataSize(cursor.value); if (!Number.isSafeInteger(assetBytes)) throw new Error() }
          catch { failure = new InboxStoreError('draft_read_only', '本机存在未知图片记录，已暂停新增。'); transaction.abort(); return }
          cursor.continue()
        }
        assetCursor.onerror = () => { failure = storageUnavailable(); transaction.abort() }
        transaction.oncomplete = () => resolve()
        transaction.onerror = () => reject(failure || storageUnavailable())
        transaction.onabort = () => reject(failure || storageUnavailable())
      })
      const readBack = await store.readDraft(draft.draft_id)
      if (!readBack || readBack.wire.payload_json !== record.wire.payload_json || readBack.wire.payload_sha256 !== record.wire.payload_sha256) {
        throw new InboxStoreError('storage_readback_failed', '草稿已写入，但本机确认读回失败。')
      }
      const parsed = assertStoredDraftRecord(readBack, draft.draft_id).draft
      for (const image of parsed.images) {
        const bytes = await store.readDraftImageBytes(draft.draft_id, image.asset_id)
        bytes.fill(0)
      }
      return readBack
    },
    async listDrafts() {
      const result = await composeList()
      return { drafts: result.drafts, invalid_count: result.invalid_count }
    },
    async readDraft(draftId) { return draftRecord(draftId) },
    async readDraftImage(draftId, assetId) {
      const draft = await readDraftPayload(draftId)
      if (!draft) throw new InboxStoreError('draft_not_found', '找不到本机草稿。')
      const meta = draft.images.find(image => image.asset_id === assetId)
      if (!meta) throw new InboxStoreError('draft_not_found', '找不到这张本机图片。')
      const bytes = await readAssetBytes(draft, assetId)
      const blobBytes = bytes.slice()
      const blob = new Blob([blobBytes.buffer as ArrayBuffer], { type: meta.mime_type })
      bytes.fill(0)
      return blob
    },
    async readDraftImageBytes(draftId, assetId) {
      const draft = await readDraftPayload(draftId)
      if (!draft) throw new InboxStoreError('draft_not_found', '找不到本机草稿。')
      return readAssetBytes(draft, assetId)
    },
    async readSubmission(draftId) {
      const id = requireUuid(draftId)
      const rows = await readPrefix(INBOX_SUBMISSION_STORE, `${id}/`)
      const parsed: StoredSubmissionRecord[] = []
      for (const row of rows) {
        const record = assertStoredSubmissionRecord(row.value, id)
        if (submissionKey(record) !== row.key) throw new InboxStoreError('draft_read_only', '本机提交意图索引不匹配。')
        parsed.push(record)
      }
      parsed.sort((left, right) => left.sequence - right.sequence)
      if (parsed.some((item, index) => item.sequence !== index + 1) || new Set(parsed.map(item => item.server_id)).size > 1) throw new InboxStoreError('draft_read_only', '本机提交意图序号或电脑绑定冲突。')
      return parsed.at(-1) ?? null
    },
    async saveSubmission(input) {
      const record = assertStoredSubmissionRecord(input)
      const draftId = JSON.parse(record.manifest_json).draft_id as string
      const id = requireUuid(draftId)
      const database = await openDatabase()
      await new Promise<void>((resolve, reject) => {
        const transaction = database.transaction([INBOX_DRAFT_STORE, INBOX_DELETION_STORE, INBOX_SUBMISSION_STORE], 'readwrite')
        const draftStore = transaction.objectStore(INBOX_DRAFT_STORE)
        const deletionStore = transaction.objectStore(INBOX_DELETION_STORE)
        const store = transaction.objectStore(INBOX_SUBMISSION_STORE)
        const rows: StoredSubmissionRecord[] = []
        let failure: Error | null = null
        let draftReady = false
        let deletionReady = false
        let draftExists = false
        let isDeleted = false
        let cursorStarted = false
        const startCursor = () => {
          if (!draftReady || !deletionReady || cursorStarted || failure) return
          cursorStarted = true
          if (!draftExists || isDeleted) {
            failure = new InboxStoreError('draft_not_found', '本机草稿已删除，未保存提交意图。')
            transaction.abort()
            return
          }
          const request = store.openCursor(IDBKeyRange.bound(`${id}/`, `${id}/\uffff`))
          request.onsuccess = () => {
            const cursor = request.result
            if (cursor) {
              try {
                const existing = assertStoredSubmissionRecord(cursor.value, id)
                if (submissionKey(existing) !== cursor.key) throw new Error()
                rows.push(existing)
                cursor.continue()
              } catch { failure = new InboxStoreError('draft_read_only', '本机提交意图不可读取，已暂停提交。'); transaction.abort() }
              return
            }
            try {
              rows.sort((left, right) => left.sequence - right.sequence)
              if (rows.some((item, index) => item.sequence !== index + 1) || new Set(rows.map(item => item.server_id)).size > 1) {
                throw new InboxStoreError('draft_read_only', '本机提交意图序号或电脑绑定冲突。')
              }
              const current = rows.at(-1)
              if (current && current.server_id !== record.server_id) throw new InboxStoreError('submission_conflict', '草稿已绑定另一台电脑，不能转投。')
              if (current && current.sequence === record.sequence) {
                if (sameSubmission(current, record)) return
                throw new InboxStoreError('submission_conflict', '同一提交序号已有不同内容，原提交意图已保留。')
              }
              if (record.sequence !== (current?.sequence ?? 0) + 1) throw new InboxStoreError('submission_conflict', '提交意图序号已变化，请重新读取草稿。')
              store.add(record, submissionKey(record))
            } catch (error) { failure = asStoreError(error); transaction.abort() }
          }
          request.onerror = () => { failure = storageUnavailable(); transaction.abort() }
        }
        const draftRequest = draftStore.get(id)
        draftRequest.onsuccess = () => {
          try {
            if (draftRequest.result !== undefined) { assertStoredDraftRecord(draftRequest.result, id); draftExists = true }
            draftReady = true
            startCursor()
          } catch { failure = new InboxStoreError('draft_read_only', '本机草稿不可读取，已暂停提交。'); transaction.abort() }
        }
        draftRequest.onerror = () => { failure = storageUnavailable(); transaction.abort() }
        const deletionRequest = deletionStore.get(id)
        deletionRequest.onsuccess = () => {
          try {
            if (deletionRequest.result !== undefined) { assertDeletion(deletionRequest.result, id); isDeleted = true }
            deletionReady = true
            startCursor()
          } catch { failure = new InboxStoreError('draft_read_only', '本机删除标记无效，已暂停提交。'); transaction.abort() }
        }
        deletionRequest.onerror = () => { failure = storageUnavailable(); transaction.abort() }
        transaction.oncomplete = () => resolve()
        transaction.onerror = () => reject(failure || storageUnavailable())
        transaction.onabort = () => reject(failure || storageUnavailable())
      })
      const saved = await store.readSubmission(id)
      if (!saved || !sameSubmission(saved, record)) throw new InboxStoreError('storage_readback_failed', '固定提交意图未能读回。')
      return saved
    },
    async readSubmissionOutcome(draftId, serverId, manifestSha256) {
      const id = requireUuid(draftId), server = requireUuid(serverId)
      const rows = await readPrefix(INBOX_OUTCOME_STORE, `${id}/`)
      const matches: Array<StoredInboxSubmissionOutcomeRecord & { draft_id: string }> = []
      for (const row of rows) {
        const checked = assertStoredOutcome(row.value, id)
        if (outcomeKey(checked) !== row.key) throw new InboxStoreError('draft_read_only', '本机提交确认状态索引不匹配。')
        if (checked.server_id === server && checked.manifest_sha256 === manifestSha256) matches.push(checked)
      }
      return highestOutcome(matches)
    },
    async saveSubmissionOutcome(input) {
      const record = assertStoredOutcome(input)
      const database = await openDatabase()
      await new Promise<void>((resolve, reject) => {
        const id = record.draft_id
        const key = outcomeKey(record)
        const transaction = database.transaction([INBOX_DRAFT_STORE, INBOX_DELETION_STORE, INBOX_SUBMISSION_STORE, INBOX_RECEIPT_STORE, INBOX_OUTCOME_STORE], 'readwrite')
        const draftStore = transaction.objectStore(INBOX_DRAFT_STORE)
        const deletionStore = transaction.objectStore(INBOX_DELETION_STORE)
        const submissionStore = transaction.objectStore(INBOX_SUBMISSION_STORE)
        const receiptStore = transaction.objectStore(INBOX_RECEIPT_STORE)
        const outcomeStore = transaction.objectStore(INBOX_OUTCOME_STORE)
        const subs: StoredSubmissionRecord[] = []
        const receipts: StoredInboxReceiptRecord[] = []
        let remaining = 4
        let failure: Error | null = null
        let draftExists = false
        let isDeleted = false
        const maybeCommit = () => {
          remaining -= 1
          if (remaining !== 0 || failure) return
          try {
            if (!draftExists || isDeleted) throw new InboxStoreError('draft_not_found', '本机草稿已删除，未保存提交结果。')
            subs.sort((left, right) => left.sequence - right.sequence)
            const current = subs.at(-1)
            if (!current || current.sequence !== record.sequence || current.server_id !== record.server_id || current.manifest_sha256 !== record.manifest_sha256) {
              throw new InboxStoreError('submission_conflict', '提交结果与当前固定意图不匹配。')
            }
            const sameServerReceipts = receipts.filter(item => item.receipt.server_id === record.server_id)
            if (sameServerReceipts.length > 0) throw new InboxStoreError('submission_conflict', '电脑已有接收回执，不能记录拒收结果。')
            const existingRequest = outcomeStore.get(key)
            existingRequest.onsuccess = () => {
              try {
                if (existingRequest.result !== undefined) {
                  const existing = assertStoredOutcome(existingRequest.result, id)
                  if (!sameOutcome(existing, record)) throw new InboxStoreError('submission_conflict', '同一提交意图已有不同拒收结果。')
                  return
                }
                outcomeStore.add(record, key)
              } catch (error) { failure = asStoreError(error); transaction.abort() }
            }
            existingRequest.onerror = () => { failure = storageUnavailable(); transaction.abort() }
          } catch (error) { failure = asStoreError(error); transaction.abort() }
        }
        const draftRequest = draftStore.get(id)
        draftRequest.onsuccess = () => {
          try { if (draftRequest.result !== undefined) { assertStoredDraftRecord(draftRequest.result, id); draftExists = true }; maybeCommit() }
          catch { failure = new InboxStoreError('draft_read_only', '本机草稿不可读取，未保存提交结果。'); transaction.abort() }
        }
        draftRequest.onerror = () => { failure = storageUnavailable(); transaction.abort() }
        const deletionRequest = deletionStore.get(id)
        deletionRequest.onsuccess = () => {
          try { if (deletionRequest.result !== undefined) { assertDeletion(deletionRequest.result, id); isDeleted = true }; maybeCommit() }
          catch { failure = new InboxStoreError('draft_read_only', '本机删除标记无效，未保存提交结果。'); transaction.abort() }
        }
        deletionRequest.onerror = () => { failure = storageUnavailable(); transaction.abort() }
        const submissionRequest = submissionStore.getAll(IDBKeyRange.bound(`${id}/`, `${id}/\uffff`))
        submissionRequest.onsuccess = () => {
          try { for (const value of submissionRequest.result) subs.push(assertStoredSubmissionRecord(value, id)); maybeCommit() }
          catch { failure = new InboxStoreError('draft_read_only', '本机提交意图不可读，未保存拒收结果。'); transaction.abort() }
        }
        submissionRequest.onerror = () => { failure = storageUnavailable(); transaction.abort() }
        const receiptRequest = receiptStore.getAll(IDBKeyRange.bound(`${id}/${record.server_id}/`, `${id}/${record.server_id}/\uffff`))
        receiptRequest.onsuccess = () => {
          try { for (const value of receiptRequest.result) receipts.push(assertStoredInboxReceiptRecord(value, { draftId: id, serverId: record.server_id })); maybeCommit() }
          catch { failure = new InboxStoreError('draft_read_only', '本机回执不可读，未保存拒收结果。'); transaction.abort() }
        }
        receiptRequest.onerror = () => { failure = storageUnavailable(); transaction.abort() }
        transaction.oncomplete = () => resolve()
        transaction.onerror = () => reject(failure || storageUnavailable())
        transaction.onabort = () => reject(failure || storageUnavailable())
      })
      return assertStoredOutcome(await readOne(INBOX_OUTCOME_STORE, outcomeKey(record)), record.draft_id)
    },
    async saveReceipt(input) {
      const record = assertStoredInboxReceiptRecord(input)
      const receipt = record.receipt
      const key = receiptKey(receipt)
      const database = await openDatabase()
      await new Promise<void>((resolve, reject) => {
        const id = receipt.draft_id
        const transaction = database.transaction([INBOX_DRAFT_STORE, INBOX_DELETION_STORE, INBOX_SUBMISSION_STORE, INBOX_RECEIPT_STORE], 'readwrite')
        const draftStore = transaction.objectStore(INBOX_DRAFT_STORE)
        const deletionStore = transaction.objectStore(INBOX_DELETION_STORE)
        const submissionStore = transaction.objectStore(INBOX_SUBMISSION_STORE)
        const receiptStore = transaction.objectStore(INBOX_RECEIPT_STORE)
        const submissions: StoredSubmissionRecord[] = []
        const receipts: StoredInboxReceiptRecord[] = []
        let remaining = 4
        let failure: Error | null = null
        let draftExists = false
        let isDeleted = false
        const maybeCommit = () => {
          remaining -= 1
          if (remaining !== 0 || failure) return
          try {
            if (!draftExists || isDeleted) throw new InboxStoreError('draft_not_found', '本机草稿已删除，未保存回执。')
            const matchingSubmission = submissions.map(value => assertStoredSubmissionRecord(value, id)).find(value =>
              value.server_id === receipt.server_id && value.manifest_sha256 === receipt.manifest_sha256
            )
            if (!matchingSubmission) throw new InboxStoreError('receipt_conflict', '电脑回执与本机固定提交意图不匹配。')
            const sameServerReceipts = receipts.map(value => assertStoredInboxReceiptRecord(value, { draftId: id }))
              .filter(value => value.receipt.server_id === receipt.server_id)
            if (sameServerReceipts.length > 0) {
              const exact = sameServerReceipts.find(value => value.receipt.manifest_sha256 === receipt.manifest_sha256)
              if (exact && sameReceipt(exact.receipt, receipt)) return
              throw new InboxStoreError('receipt_conflict', '本机已保存另一份电脑回执，原回执未覆盖。')
            }
            receiptStore.add(record, key)
          } catch (error) { failure = asStoreError(error); transaction.abort() }
        }
        const draftRequest = draftStore.get(id)
        draftRequest.onsuccess = () => {
          try { if (draftRequest.result !== undefined) { assertStoredDraftRecord(draftRequest.result, id); draftExists = true }; maybeCommit() }
          catch { failure = new InboxStoreError('draft_read_only', '本机草稿不可读取，未保存回执。'); transaction.abort() }
        }
        draftRequest.onerror = () => { failure = storageUnavailable(); transaction.abort() }
        const deletionRequest = deletionStore.get(id)
        deletionRequest.onsuccess = () => {
          try { if (deletionRequest.result !== undefined) { assertDeletion(deletionRequest.result, id); isDeleted = true }; maybeCommit() }
          catch { failure = new InboxStoreError('draft_read_only', '本机删除标记无效，未保存回执。'); transaction.abort() }
        }
        deletionRequest.onerror = () => { failure = storageUnavailable(); transaction.abort() }
        const submissionRequest = submissionStore.getAll(IDBKeyRange.bound(`${id}/`, `${id}/\uffff`))
        submissionRequest.onsuccess = () => { submissions.push(...submissionRequest.result as StoredSubmissionRecord[]); maybeCommit() }
        submissionRequest.onerror = () => { failure = storageUnavailable(); transaction.abort() }
        const receiptRequest = receiptStore.getAll(IDBKeyRange.bound(`${id}/`, `${id}/\uffff`))
        receiptRequest.onsuccess = () => { receipts.push(...receiptRequest.result as StoredInboxReceiptRecord[]); maybeCommit() }
        receiptRequest.onerror = () => { failure = storageUnavailable(); transaction.abort() }
        transaction.oncomplete = () => resolve()
        transaction.onerror = () => reject(failure || storageUnavailable())
        transaction.onabort = () => reject(failure || storageUnavailable())
      })
      const saved = assertStoredInboxReceiptRecord(await readOne(INBOX_RECEIPT_STORE, key), { draftId: receipt.draft_id, serverId: receipt.server_id, manifestSha256: receipt.manifest_sha256, purpose: receipt.purpose })
      if (!sameReceipt(saved.receipt, receipt)) throw new InboxStoreError('storage_readback_failed', '电脑回执已收到，但本机读回不一致。')
      return saved
    },
    async readReceipt(draftId, serverId) {
      const id = requireUuid(draftId), server = requireUuid(serverId)
      const rows = await readPrefix(INBOX_RECEIPT_STORE, `${id}/`)
      const matches: StoredInboxReceiptRecord[] = []
      for (const row of rows) {
        const record = assertStoredInboxReceiptRecord(row.value, { draftId: id })
        if (receiptKey(record.receipt) !== row.key) throw new InboxStoreError('draft_read_only', '本机回执索引不匹配。')
        if (record.receipt.server_id === server) matches.push(record)
      }
      const unique = new Map(matches.map(record => [`${record.receipt.manifest_sha256}/${record.receipt.receipt_id}`, record]))
      if (unique.size > 1) throw new InboxStoreError('receipt_conflict', '本机存在冲突电脑回执，未标记为已接收。')
      return matches[0] ?? null
    },
    async saveStatus(input) {
      const record = assertStoredInboxStatusRecord(input)
      const status = record.status
      const current = await store.readStatus(status.receipt.draft_id, status.receipt.server_id, status.receipt.manifest_sha256)
      if (current && Date.parse(status.checked_at) < Date.parse(current.status.checked_at)) return current
      const key = statusKey(record)
      const database = await openDatabase()
      await new Promise<void>((resolve, reject) => {
        const id = status.receipt.draft_id
        const transaction = database.transaction([INBOX_DRAFT_STORE, INBOX_DELETION_STORE, INBOX_RECEIPT_STORE, INBOX_STATUS_STORE], 'readwrite')
        const draftRequest = transaction.objectStore(INBOX_DRAFT_STORE).get(id)
        const deletionRequest = transaction.objectStore(INBOX_DELETION_STORE).get(id)
        const receiptRequest = transaction.objectStore(INBOX_RECEIPT_STORE).get(receiptKey(status.receipt))
        const statusStore = transaction.objectStore(INBOX_STATUS_STORE)
        let remaining = 3
        let failure: Error | null = null
        let draftExists = false
        let isDeleted = false
        let savedReceipt: StoredInboxReceiptRecord | null = null
        const maybeCommit = () => {
          remaining -= 1
          if (remaining !== 0 || failure) return
          try {
            if (!draftExists || isDeleted) throw new InboxStoreError('draft_not_found', '本机草稿已删除，未保存处理状态。')
            if (!savedReceipt || !sameReceipt(savedReceipt.receipt, status.receipt)) throw new InboxStoreError('status_invalid', '处理状态没有对应的本机接收回执。')
            const existingRequest = statusStore.get(key)
            existingRequest.onsuccess = () => {
              try {
                if (existingRequest.result !== undefined) {
                  const existing = assertStoredInboxStatusRecord(existingRequest.result, status.receipt)
                  if (!sameStatus(existing.status, status)) throw new InboxStoreError('status_invalid', '本机同一状态记录身份冲突。')
                  return
                }
                statusStore.add(record, key)
              } catch (error) { failure = asStoreError(error); transaction.abort() }
            }
            existingRequest.onerror = () => { failure = storageUnavailable(); transaction.abort() }
          } catch (error) { failure = asStoreError(error); transaction.abort() }
        }
        draftRequest.onsuccess = () => {
          try { if (draftRequest.result !== undefined) { assertStoredDraftRecord(draftRequest.result, id); draftExists = true }; maybeCommit() }
          catch { failure = new InboxStoreError('draft_read_only', '本机草稿不可读取，未保存处理状态。'); transaction.abort() }
        }
        draftRequest.onerror = () => { failure = storageUnavailable(); transaction.abort() }
        deletionRequest.onsuccess = () => {
          try { if (deletionRequest.result !== undefined) { assertDeletion(deletionRequest.result, id); isDeleted = true }; maybeCommit() }
          catch { failure = new InboxStoreError('draft_read_only', '本机删除标记无效，未保存处理状态。'); transaction.abort() }
        }
        deletionRequest.onerror = () => { failure = storageUnavailable(); transaction.abort() }
        receiptRequest.onsuccess = () => {
          try { if (receiptRequest.result !== undefined) savedReceipt = assertStoredInboxReceiptRecord(receiptRequest.result, { draftId: id, serverId: status.receipt.server_id, manifestSha256: status.receipt.manifest_sha256 }); maybeCommit() }
          catch { failure = new InboxStoreError('receipt_conflict', '本机接收回执不可读取，未保存处理状态。'); transaction.abort() }
        }
        receiptRequest.onerror = () => { failure = storageUnavailable(); transaction.abort() }
        transaction.oncomplete = () => resolve()
        transaction.onerror = () => reject(failure || storageUnavailable())
        transaction.onabort = () => reject(failure || storageUnavailable())
      })
      const saved = assertStoredInboxStatusRecord(await readOne(INBOX_STATUS_STORE, key), status.receipt)
      if (!sameStatus(saved.status, status)) throw new InboxStoreError('storage_readback_failed', '处理状态已更新，但本机读回不一致。')
      return saved
    },
    async readStatus(draftId, serverId, manifestSha256) {
      const id = requireUuid(draftId), server = requireUuid(serverId)
      const receiptRecord = await store.readReceipt(id, server)
      if (!receiptRecord || receiptRecord.receipt.manifest_sha256 !== manifestSha256) return null
      const rows = await readPrefix(INBOX_STATUS_STORE, `${id}/${server}/${manifestSha256}/`)
      const parsed: StoredInboxStatusRecord[] = []
      for (const row of rows) {
        const record = assertStoredInboxStatusRecord(row.value, receiptRecord.receipt)
        if (statusKey(record) !== row.key) throw new InboxStoreError('draft_read_only', '本机状态索引不匹配。')
        parsed.push(record)
      }
      parsed.sort((left, right) => Date.parse(left.status.checked_at) - Date.parse(right.status.checked_at) || left.saved_at.localeCompare(right.saved_at))
      return parsed.at(-1) ?? null
    },
    async deleteDraft(input) {
      const deletion = assertDeletion(input, input.draft_id)
      const database = await openDatabase()
      await new Promise<void>((resolve, reject) => {
        const id = deletion.draft_id
        const transaction = database.transaction([INBOX_DRAFT_STORE, INBOX_ASSET_STORE, INBOX_SUBMISSION_STORE, INBOX_OUTCOME_STORE, INBOX_RECEIPT_STORE, INBOX_STATUS_STORE, INBOX_DELETION_STORE], 'readwrite')
        const draftStore = transaction.objectStore(INBOX_DRAFT_STORE)
        const deletionStore = transaction.objectStore(INBOX_DELETION_STORE)
        const submissionsStore = transaction.objectStore(INBOX_SUBMISSION_STORE)
        const outcomesStore = transaction.objectStore(INBOX_OUTCOME_STORE)
        const receiptsStore = transaction.objectStore(INBOX_RECEIPT_STORE)
        const statusesStore = transaction.objectStore(INBOX_STATUS_STORE)
        const assetsStore = transaction.objectStore(INBOX_ASSET_STORE)
        const submissions: StoredSubmissionRecord[] = []
        const outcomes: Array<StoredInboxSubmissionOutcomeRecord & { draft_id: string }> = []
        const receipts: StoredInboxReceiptRecord[] = []
        let remaining = 5
        let failure: Error | null = null
        let draftExists = false
        let isDeleted = false
        const finishRead = () => {
          remaining -= 1
          if (remaining !== 0 || failure) return
          try {
            if (!draftExists || isDeleted) return
            submissions.sort((left, right) => left.sequence - right.sequence)
            if (submissions.some((item, index) => item.sequence !== index + 1) || new Set(submissions.map(item => item.server_id)).size > 1) {
              throw new InboxStoreError('draft_read_only', '本机提交意图序号或电脑绑定冲突，未删除原图。')
            }
            if (outcomes.some(item => !submissions.some(submission => submission.sequence === item.sequence &&
              submission.server_id === item.server_id && submission.manifest_sha256 === item.manifest_sha256))) {
              throw new InboxStoreError('draft_read_only', '本机提交结果无法关联固定意图，未删除原图。')
            }
            const latest = submissions.at(-1)
            if (latest) {
              const serverReceipts = receipts.filter(item => item.receipt.server_id === latest.server_id)
              const exactReceipt = serverReceipts.find(item => item.receipt.manifest_sha256 === latest.manifest_sha256)
              if (receipts.some(item => item.receipt.server_id !== latest.server_id) ||
                  (serverReceipts.length > 0 && (!exactReceipt || serverReceipts.length > 1))) {
                throw new InboxStoreError('receipt_conflict', '本机接收回执与当前提交不匹配，未删除原图。')
              }
              if (!exactReceipt) {
                const exactOutcome = outcomes.some(item => item.draft_id === id && item.sequence === latest.sequence &&
                  item.server_id === latest.server_id && item.manifest_sha256 === latest.manifest_sha256 &&
                  (item.resolution === 'context_stale' || item.resolution === 'rejected'))
                if (!exactOutcome) throw new InboxStoreError('draft_read_only', '提交结果尚未确认，不能删除本机原图。')
              }
            } else if (receipts.length > 0 || outcomes.length > 0) {
              throw new InboxStoreError('draft_read_only', '本机有无法关联的提交记录，未删除原图。')
            }

            deletionStore.add(deletion, id)
            draftStore.delete(id)
            assetsStore.delete(IDBKeyRange.bound(`${id}/`, `${id}/\uffff`))
            submissionsStore.delete(IDBKeyRange.bound(`${id}/`, `${id}/\uffff`))
            outcomesStore.delete(IDBKeyRange.bound(`${id}/`, `${id}/\uffff`))
            receiptsStore.delete(IDBKeyRange.bound(`${id}/`, `${id}/\uffff`))
            statusesStore.delete(IDBKeyRange.bound(`${id}/`, `${id}/\uffff`))
          } catch (error) { failure = asStoreError(error); transaction.abort() }
        }
        const draftRequest = draftStore.get(id)
        draftRequest.onsuccess = () => {
          try { if (draftRequest.result !== undefined) { assertStoredDraftRecord(draftRequest.result, id); draftExists = true }; finishRead() }
          catch { failure = new InboxStoreError('draft_read_only', '本机草稿不可读取，未删除原图。'); transaction.abort() }
        }
        draftRequest.onerror = () => { failure = storageUnavailable(); transaction.abort() }
        const deletionRequest = deletionStore.get(id)
        deletionRequest.onsuccess = () => {
          try { if (deletionRequest.result !== undefined) { assertDeletion(deletionRequest.result, id); isDeleted = true }; finishRead() }
          catch { failure = new InboxStoreError('draft_read_only', '本机删除标记无效，未删除原图。'); transaction.abort() }
        }
        deletionRequest.onerror = () => { failure = storageUnavailable(); transaction.abort() }
        const collect = <T>(storeName: string, keyRange: IDBKeyRange, parse: (value: unknown, key: string) => T, push: (value: T) => void) => {
          const request = transaction.objectStore(storeName).openCursor(keyRange)
          request.onsuccess = () => {
            const cursor = request.result
            if (!cursor) { finishRead(); return }
            try {
              if (typeof cursor.key !== 'string') throw new Error()
              push(parse(cursor.value, cursor.key))
              cursor.continue()
            } catch { failure = new InboxStoreError('draft_read_only', '本机提交/回执记录不可读取，未删除原图。'); transaction.abort() }
          }
          request.onerror = () => { failure = storageUnavailable(); transaction.abort() }
        }
        collect(INBOX_SUBMISSION_STORE, IDBKeyRange.bound(`${id}/`, `${id}/\uffff`), (value, key) => {
          const checked = assertStoredSubmissionRecord(value, id)
          if (submissionKey(checked) !== key) throw new Error()
          return checked
        }, value => submissions.push(value))
        collect(INBOX_OUTCOME_STORE, IDBKeyRange.bound(`${id}/`, `${id}/\uffff`), (value, key) => {
          const checked = assertStoredOutcome(value, id)
          if (outcomeKey(checked) !== key) throw new Error()
          return checked
        }, value => outcomes.push(value))
        collect(INBOX_RECEIPT_STORE, IDBKeyRange.bound(`${id}/`, `${id}/\uffff`), (value, key) => {
          const checked = assertStoredInboxReceiptRecord(value, { draftId: id })
          if (receiptKey(checked.receipt) !== key) throw new Error()
          return checked
        }, value => receipts.push(value))
        transaction.oncomplete = () => resolve()
        transaction.onerror = () => reject(failure || storageUnavailable())
        transaction.onabort = () => reject(failure || storageUnavailable())
      })
      if (await store.readDraft(deletion.draft_id)) throw new InboxStoreError('storage_readback_failed', '本机删除未完成，草稿仍保留。')
    }
  }

  return store
}

function assertAssetBytes(meta: Draft['images'][number], bytes: Uint8Array): void {
  if (bytes.byteLength !== meta.byte_size || inboxBytesSha256(bytes) !== meta.sha256 || sniffImageMime(bytes) !== meta.mime_type) {
    throw new InboxStoreError('asset_invalid', '原图字节、类型或摘要与草稿清单不一致。')
  }
}

async function validateBlob(meta: Draft['images'][number], blob: Blob): Promise<void> {
  if (blob.size !== meta.byte_size) throw new InboxStoreError('asset_invalid', '原图大小与草稿清单不一致。')
  let bytes: Uint8Array | null = null
  try {
    bytes = new Uint8Array(await blob.arrayBuffer())
    assertAssetBytes(meta, bytes)
  } catch (error) {
    if (error instanceof InboxStoreError) throw error
    throw new InboxStoreError('asset_invalid', '原图无法读取或摘要不匹配。')
  } finally { bytes?.fill(0) }
}

function assertAssetRecord(input: unknown, draftId: string, meta: Draft['images'][number]): RawStoredAsset {
  if (!input || typeof input !== 'object' || Array.isArray(input)) throw new Error('asset_record_invalid')
  const value = input as Record<string, unknown>
  if (Object.keys(value).sort().join(',') !== 'asset_id,byte_size,data,draft_id,mime_type,sha256,storage_schema_version' ||
      value.storage_schema_version !== 1 || value.draft_id !== draftId || value.asset_id !== meta.asset_id || value.sha256 !== meta.sha256 ||
      value.byte_size !== meta.byte_size || value.mime_type !== meta.mime_type || !(value.data instanceof Blob)) throw new Error('asset_record_invalid')
  return value as unknown as RawStoredAsset
}

function assetDataSize(input: unknown): number {
  if (!input || typeof input !== 'object' || Array.isArray(input)) throw new Error('asset_record_invalid')
  const value = input as Record<string, unknown>
  if (value.storage_schema_version !== 1 || !isInboxUuid(value.draft_id) || !isInboxUuid(value.asset_id) ||
      typeof value.sha256 !== 'string' || !/^[0-9a-f]{64}$/.test(value.sha256) ||
      typeof value.byte_size !== 'number' || !Number.isSafeInteger(value.byte_size) || value.byte_size < 1 ||
      !(value.data instanceof Blob) || value.data.size !== value.byte_size) throw new Error('asset_record_invalid')
  return value.byte_size
}

function assertManifestForDraft(input: unknown, draft: Draft, serverId: string): SubmissionManifest {
  return assertSubmissionManifest(input, { draft, serverId })
}

function assertStoredOutcome(input: unknown, expectedDraftId?: string): StoredInboxSubmissionOutcomeRecord & { draft_id: string } {
  return assertStoredInboxSubmissionOutcomeRecord(input, expectedDraftId)
}

function assertDeletion(input: unknown, expectedDraftId: string): InboxDeletionRecord {
  return assertInboxDeletionRecord(input, expectedDraftId)
}

function nativeDraftDirectory(root: string, draftId: string): string { return `${root}/${requireUuid(draftId)}` }
function nativeAssetPath(root: string, draftId: string, assetId: string, sha256: string): string { return `${nativeDraftDirectory(root, draftId)}/assets/${requireUuid(assetId)}-${sha256}.bin` }
function submissionFileName(record: StoredSubmissionRecord): string { return `${record.sequence}-${record.manifest_sha256}.json` }
function outcomeFileName(record: StoredInboxSubmissionOutcomeRecord & { draft_id: string }): string { return `${record.sequence}-${record.manifest_sha256}-${record.resolution}.json` }
function submissionKey(record: StoredSubmissionRecord): string { return `${JSON.parse(record.manifest_json).draft_id}/${submissionFileName(record)}` }
function outcomeKey(record: StoredInboxSubmissionOutcomeRecord & { draft_id: string }): string { return `${record.draft_id}/${outcomeFileName(record)}` }
function highestOutcome<T extends StoredInboxSubmissionOutcomeRecord>(records: T[]): T | null {
  return records.find(record => record.resolution === 'context_stale') ?? records.find(record => record.resolution === 'rejected') ?? null
}
function assetKey(draftId: string, assetId: string): string { return `${requireUuid(draftId)}/${requireUuid(assetId)}` }
function receiptFileName(receipt: InboxReceipt): string { return `${receipt.server_id}-${receipt.manifest_sha256}.json` }
function receiptKey(receipt: InboxReceipt): string { return `${receipt.draft_id}/${receipt.server_id}/${receipt.manifest_sha256}` }
function statusKey(record: StoredInboxStatusRecord): string { return `${record.status.receipt.draft_id}/${record.status.receipt.server_id}/${record.status.receipt.manifest_sha256}/${record.status.checked_at.replace(/[^0-9A-Za-z]/g, '-')}-${record.saved_at.replace(/[^0-9A-Za-z]/g, '-')}` }
function parentPath(path: string): string { return path.slice(0, path.lastIndexOf('/')) }

function requireUuid(value: unknown): string {
  const normalized = normalizeInboxUuid(value)
  if (!normalized) throw new InboxStoreError('draft_read_only', '本机收件箱记录身份无效。')
  return normalized
}

function sameDraftRecord(left: unknown, right: unknown): boolean {
  try {
    const a = assertStoredDraftRecord(left), b = assertStoredDraftRecord(right)
    return a.record.wire.payload_json === b.record.wire.payload_json && a.record.wire.payload_sha256 === b.record.wire.payload_sha256
  } catch { return false }
}

function sameStoredDraftRecord(left: unknown, right: unknown): boolean {
  try {
    const a = assertStoredDraftRecord(left).record, b = assertStoredDraftRecord(right).record
    return a.storage_schema_version === b.storage_schema_version && a.saved_at === b.saved_at &&
      a.wire.schema_version === b.wire.schema_version && a.wire.payload_json === b.wire.payload_json && a.wire.payload_sha256 === b.wire.payload_sha256
  } catch { return false }
}

function sameSubmission(left: StoredSubmissionRecord, right: StoredSubmissionRecord): boolean {
  return left.storage_schema_version === right.storage_schema_version && left.sequence === right.sequence && left.server_id === right.server_id &&
    left.manifest_json === right.manifest_json && left.manifest_sha256 === right.manifest_sha256
}

function sameStoredSubmissionRecord(left: StoredSubmissionRecord, right: StoredSubmissionRecord): boolean {
  return left.saved_at === right.saved_at && sameSubmission(left, right)
}

function sameReceipt(left: InboxReceipt, right: InboxReceipt): boolean {
  return left.schema_version === right.schema_version && left.receipt_id === right.receipt_id && left.server_id === right.server_id &&
    left.draft_id === right.draft_id && left.manifest_sha256 === right.manifest_sha256 && left.purpose === right.purpose &&
    left.target_kind === right.target_kind && left.target_id === right.target_id && left.initial_job_id === right.initial_job_id &&
    left.received_at === right.received_at && left.status === right.status
}

function sameReceiptRecord(left: unknown, right: unknown): boolean {
  try { return sameReceipt(assertStoredInboxReceiptRecord(left).receipt, assertStoredInboxReceiptRecord(right).receipt) }
  catch { return false }
}

function sameStoredInboxReceiptRecord(left: unknown, right: unknown): boolean {
  try {
    const a = assertStoredInboxReceiptRecord(left), b = assertStoredInboxReceiptRecord(right)
    return a.saved_at === b.saved_at && sameReceipt(a.receipt, b.receipt)
  } catch { return false }
}

function sameStatus(left: InboxDraftStatus, right: InboxDraftStatus): boolean {
  return sameReceipt(left.receipt, right.receipt) && left.checked_at === right.checked_at && left.processing_state === right.processing_state && left.message === right.message
}

function sameOutcome(left: StoredInboxSubmissionOutcomeRecord, right: StoredInboxSubmissionOutcomeRecord): boolean {
  return left.storage_schema_version === right.storage_schema_version && left.sequence === right.sequence &&
    left.draft_id === right.draft_id && left.server_id === right.server_id &&
    left.manifest_sha256 === right.manifest_sha256 && left.resolution === right.resolution
}

function sameStatusRecord(left: unknown, right: unknown): boolean {
  try { return sameStatus(assertStoredInboxStatusRecord(left).status, assertStoredInboxStatusRecord(right).status) }
  catch { return false }
}

function sameStoredInboxStatusRecord(left: unknown, right: unknown): boolean {
  try {
    const a = assertStoredInboxStatusRecord(left), b = assertStoredInboxStatusRecord(right)
    return a.saved_at === b.saved_at && sameStatus(a.status, b.status)
  } catch { return false }
}

function sameStoredOutcomeRecord(left: StoredInboxSubmissionOutcomeRecord, right: StoredInboxSubmissionOutcomeRecord): boolean {
  return left.saved_at === right.saved_at && sameOutcome(left, right)
}

function sameDeletionRecord(left: InboxDeletionRecord, right: InboxDeletionRecord): boolean {
  return left.storage_schema_version === right.storage_schema_version && left.saved_at === right.saved_at &&
    left.draft_id === right.draft_id && left.deleted_at === right.deleted_at
}

function bytesEqual(left: Uint8Array, right: Uint8Array): boolean {
  if (left.byteLength !== right.byteLength) return false
  for (let i = 0; i < left.byteLength; i += 1) if (left[i] !== right[i]) return false
  return true
}

function sameJson(left: unknown, right: unknown): boolean {
  return JSON.stringify(left) === JSON.stringify(right)
}

function conflictForPath(path: string): InboxStoreError {
  return path.endsWith('draft.json')
    ? new InboxStoreError('draft_conflict', '本机已存在不同内容的同一草稿，原记录未覆盖。')
    : new InboxStoreError('submission_conflict', '本机已存在不同内容的同一固定记录，原记录未覆盖。')
}

function conflict(message: string): InboxStoreError { return new InboxStoreError('submission_conflict', message) }
function storageUnavailable(): InboxStoreError { return new InboxStoreError('storage_unavailable', '本机收件箱存储暂时不可用。') }
function writeFailed(): InboxStoreError { return new InboxStoreError('storage_write_failed', '本机未能保存收件箱资料；原有有效资料仍保留。') }
function asStoreError(error: unknown): InboxStoreError {
  return error instanceof InboxStoreError ? error : error instanceof InboxValidationError
    ? new InboxStoreError('draft_read_only', error.message)
    : storageUnavailable()
}
function mapRecordError(error: unknown, fallback: string): InboxStoreError {
  if (error instanceof InboxStoreError) return error
  if (error instanceof InboxValidationError) return new InboxStoreError('draft_read_only', error.message || fallback)
  return new InboxStoreError('draft_read_only', fallback)
}

function withNativeWriteLock<T>(operation: () => Promise<T>): Promise<T> {
  const queued = nativeWriteQueue.then(operation)
  nativeWriteQueue = queued.then(() => undefined, () => undefined)
  return queued
}

let nativeWriteQueue: Promise<void> = Promise.resolve()
let stageSequence = 0
function newStageId(): string {
  const bytes = new Uint8Array(12)
  globalThis.crypto.getRandomValues(bytes)
  return `${Date.now().toString(36)}-${++stageSequence}-${[...bytes].map(value => value.toString(16).padStart(2, '0')).join('')}`
}

async function cleanupStage(path: string, filesystem?: FilesystemPlugin, directory?: Directory): Promise<void> {
  if (!filesystem || !directory) return
  try { await filesystem.deleteFile({ path, directory }) }
  catch { /* Only remove this call's unique temporary file. */ }
}
