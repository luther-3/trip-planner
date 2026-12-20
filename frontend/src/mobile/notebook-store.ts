import { Directory, Encoding } from '@capacitor/filesystem'
import type { FilesystemPlugin } from '@capacitor/filesystem'
import { assertNoDuplicateJsonKeys, BackupValidationError, chargeBackupRecord, createBackupExportBudget, notebookReceiptRestoreTargetKey, notebookRevisionRestoreTargetKey } from './backup-validation'
import type { BackupRestorePermit, PersonalBackupExportBudget } from './backup-types'
import { mobilePlatform } from './platform'
import type { Notebook, NotebookReadResult, Receipt, StoredNotebookRecord, StoredReceiptRecord } from './notebook-types'
import {
  assertReceipt,
  assertStoredNotebookRecord,
  assertStoredReceiptRecord,
  assertNotebookWire,
  MAX_NOTEBOOK_LOCAL_RECORD_BYTES,
  normalizeNotebookUuid,
  notebookPayloadSha256,
  NotebookValidationError
} from './notebook-validation'
import type { SnapshotPayload } from './snapshot-types'

export const NOTEBOOK_DATABASE_NAME = 'trip-planner.mobile.notebooks.v1'
export const NOTEBOOK_REVISION_STORE = 'notebooks'
export const NOTEBOOK_RECEIPT_STORE = 'receipts'
const NOTEBOOK_DATABASE_VERSION = 1
const NOTEBOOK_ROOT = 'trip-planner/mobile-notebooks/v1'

let nativeNotebookWriteQueue: Promise<void> = Promise.resolve()

export type NotebookStoreErrorCode =
  | 'storage_unavailable'
  | 'storage_write_failed'
  | 'storage_readback_failed'
  | 'notebook_conflict'
  | 'notebook_read_only'
  | 'notebook_missing'
  | 'receipt_conflict'
  | 'restore_not_allowed'
  | 'invalid_notebook'

export class NotebookStoreError extends Error {
  constructor(readonly code: NotebookStoreErrorCode, message: string) {
    super(message)
    this.name = 'NotebookStoreError'
  }
}

/** Internal state also carries the immutable wire for backup; the UI gets only NotebookReadResult. */
export interface NotebookStoreReadState extends NotebookReadResult {
  record: StoredNotebookRecord | null
}

export interface NotebookStore {
  read(snapshot: SnapshotPayload): Promise<NotebookStoreReadState>
  mutate(
    snapshot: SnapshotPayload,
    expectedNotebookRevision: number | null,
    update: (current: Notebook | null) => Notebook
  ): Promise<NotebookStoreReadState>
  saveReceipt(snapshot: SnapshotPayload, input: unknown): Promise<NotebookStoreReadState>
  exportAll(budget?: PersonalBackupExportBudget): Promise<{ revisions: StoredNotebookRecord[]; receipts: StoredReceiptRecord[] }>
  restoreRevision(record: StoredNotebookRecord, permit: BackupRestorePermit): Promise<StoredNotebookRecord>
  restoreReceipt(record: StoredReceiptRecord, permit: BackupRestorePermit): Promise<StoredReceiptRecord>
}

interface RawStoredRow {
  key: string
  value?: unknown
  readError?: unknown
}

interface NotebookCandidate {
  record: StoredNotebookRecord
  notebook: Notebook
}

interface ReceiptCandidate {
  record: StoredReceiptRecord
}

interface AnalyzedState extends NotebookStoreReadState {
  candidates: NotebookCandidate[]
}

interface PortableNotebookRecords {
  revisions: StoredNotebookRecord[]
  receipts: StoredReceiptRecord[]
}

const REVISION_FILENAME = /^n([1-9]\d*)-([0-9a-f]{64})\.json$/
const RECEIPT_FILENAME = /^r([1-9]\d*)-([0-9a-f]{64})\.json$/

export function createNotebookStore(): NotebookStore {
  if (mobilePlatform.isNative()) return createFilesystemNotebookStore(mobilePlatform.filesystem)
  return createIndexedDbNotebookStore()
}

export function createFilesystemNotebookStore(
  filesystem: FilesystemPlugin,
  options: { directory?: Directory; root?: string } = {}
): NotebookStore {
  const directory = options.directory ?? Directory.Data
  const root = options.root ?? NOTEBOOK_ROOT

  async function ensureDirectory(path: string): Promise<void> {
    try {
      const entry = await filesystem.stat({ path, directory })
      if (entry.type !== 'directory') throw new NotebookStoreError('storage_unavailable', '本机个人记录目录类型不正确')
    } catch (error) {
      if (!isNotFound(error)) throw storageUnavailable(error)
      try { await filesystem.mkdir({ path, directory, recursive: true }) }
      catch (mkdirError) { throw storageUnavailable(mkdirError) }
    }
  }

  async function readRecord(path: string, snapshot: SnapshotIdentity, checkFilename = true): Promise<NotebookCandidate> {
    let stat: Awaited<ReturnType<FilesystemPlugin['stat']>>
    try { stat = await filesystem.stat({ path, directory }) }
    catch (error) {
      if (isNotFound(error)) throw error
      throw storageUnavailable(error)
    }
    if (stat.type !== 'file' || !Number.isFinite(stat.size) || stat.size < 0 || stat.size > MAX_NOTEBOOK_LOCAL_RECORD_BYTES) {
      throw new NotebookValidationError('invalid_notebook', '本机个人记录文件大小或类型无效')
    }
    let result: Awaited<ReturnType<FilesystemPlugin['readFile']>>
    try { result = await filesystem.readFile({ path, directory, encoding: Encoding.UTF8 }) }
    catch (error) {
      if (isNotFound(error)) throw error
      throw storageUnavailable(error)
    }
    if (typeof result.data !== 'string') throw new NotebookValidationError('invalid_notebook', '本机个人记录不是有效文本')
    let input: unknown
    try { input = JSON.parse(result.data) as unknown }
    catch { throw new NotebookValidationError('invalid_notebook', '本机个人记录无法解析') }
    const validated = assertStoredNotebookRecord(input, snapshot)
    if (checkFilename && snapshotKeyForNotebook(validated.notebook, validated.record.wire.payload_sha256) !== path.slice(path.lastIndexOf('/') + 1)) {
      throw new NotebookValidationError('invalid_notebook', '本机个人记录文件名与内容不匹配')
    }
    return validated
  }

  async function readReceiptRecord(path: string, snapshot: SnapshotIdentity, checkFilename = true): Promise<ReceiptCandidate> {
    let stat: Awaited<ReturnType<FilesystemPlugin['stat']>>
    try { stat = await filesystem.stat({ path, directory }) }
    catch (error) {
      if (isNotFound(error)) throw error
      throw storageUnavailable(error)
    }
    if (stat.type !== 'file' || !Number.isFinite(stat.size) || stat.size < 0 || stat.size > MAX_NOTEBOOK_LOCAL_RECORD_BYTES) {
      throw new NotebookValidationError('invalid_receipt', '本机回执文件大小或类型无效')
    }
    let result: Awaited<ReturnType<FilesystemPlugin['readFile']>>
    try { result = await filesystem.readFile({ path, directory, encoding: Encoding.UTF8 }) }
    catch (error) {
      if (isNotFound(error)) throw error
      throw storageUnavailable(error)
    }
    if (typeof result.data !== 'string') throw new NotebookValidationError('invalid_receipt', '本机回执不是有效文本')
    let input: unknown
    try { input = JSON.parse(result.data) as unknown }
    catch { throw new NotebookValidationError('invalid_receipt', '本机回执无法解析') }
    const record = assertStoredReceiptRecord(input, snapshot)
    if (checkFilename && receiptKeyFor(record.receipt) !== path.slice(path.lastIndexOf('/') + 1)) {
      throw new NotebookValidationError('invalid_receipt', '本机回执文件名与内容不匹配')
    }
    return { record }
  }

  async function readPortableNotebookRecord(path: string): Promise<NotebookCandidate> {
    let stat: Awaited<ReturnType<FilesystemPlugin['stat']>>
    try { stat = await filesystem.stat({ path, directory }) }
    catch (error) {
      if (isNotFound(error)) throw error
      throw storageUnavailable(error)
    }
    if (stat.type !== 'file' || !Number.isFinite(stat.size) || stat.size < 0 || stat.size > MAX_NOTEBOOK_LOCAL_RECORD_BYTES) {
      throw invalidPortableNotebook('本机个人记录文件大小或类型无效')
    }
    let result: Awaited<ReturnType<FilesystemPlugin['readFile']>>
    try { result = await filesystem.readFile({ path, directory, encoding: Encoding.UTF8 }) }
    catch (error) {
      if (isNotFound(error)) throw error
      throw storageUnavailable(error)
    }
    if (typeof result.data !== 'string') throw invalidPortableNotebook('本机个人记录文件不是有效文本')
    assertNoDuplicateJsonKeys(result.data)
    let parsed: unknown
    try { parsed = JSON.parse(result.data) as unknown }
    catch { throw invalidPortableNotebook('本机个人记录文件无法解析') }
    const checked = validatePortableNotebookRecord(parsed)
    return { record: checked.record, notebook: checked.notebook }
  }

  async function readPortableNotebookRecordAt(path: string, identity: SnapshotIdentity): Promise<NotebookCandidate> {
    const candidate = await readPortableNotebookRecord(path)
    if (candidate.notebook.server_id !== identity.server_id || candidate.notebook.trip_id !== identity.trip_id ||
      snapshotKeyForNotebook(candidate.notebook, candidate.record.wire.payload_sha256) !== path.slice(path.lastIndexOf('/') + 1)) {
      throw invalidPortableNotebook('本机个人记录文件名与来源身份不匹配')
    }
    return candidate
  }

  async function readPortableReceiptRecord(path: string, identity: SnapshotIdentity): Promise<ReceiptCandidate> {
    let stat: Awaited<ReturnType<FilesystemPlugin['stat']>>
    try { stat = await filesystem.stat({ path, directory }) }
    catch (error) {
      if (isNotFound(error)) throw error
      throw storageUnavailable(error)
    }
    if (stat.type !== 'file' || !Number.isFinite(stat.size) || stat.size < 0 || stat.size > MAX_NOTEBOOK_LOCAL_RECORD_BYTES) {
      throw invalidPortableNotebook('本机回执文件大小或类型无效')
    }
    let result: Awaited<ReturnType<FilesystemPlugin['readFile']>>
    try { result = await filesystem.readFile({ path, directory, encoding: Encoding.UTF8 }) }
    catch (error) {
      if (isNotFound(error)) throw error
      throw storageUnavailable(error)
    }
    if (typeof result.data !== 'string') throw invalidPortableNotebook('本机回执文件不是有效文本')
    assertNoDuplicateJsonKeys(result.data)
    let parsed: unknown
    try { parsed = JSON.parse(result.data) as unknown }
    catch { throw invalidPortableNotebook('本机回执文件无法解析') }
    const checked = validatePortableReceiptRecord(parsed)
    if (checked.receipt.server_id !== identity.server_id || checked.receipt.trip_id !== identity.trip_id ||
      receiptKeyFor(checked.receipt) !== path.slice(path.lastIndexOf('/') + 1)) {
      throw invalidPortableNotebook('本机回执文件名与来源身份不匹配')
    }
    return { record: checked.record }
  }

  async function readPortableReceiptRecordUnbound(path: string): Promise<ReceiptCandidate> {
    let stat: Awaited<ReturnType<FilesystemPlugin['stat']>>
    try { stat = await filesystem.stat({ path, directory }) }
    catch (error) {
      if (isNotFound(error)) throw error
      throw storageUnavailable(error)
    }
    if (stat.type !== 'file' || !Number.isFinite(stat.size) || stat.size < 0 || stat.size > MAX_NOTEBOOK_LOCAL_RECORD_BYTES) {
      throw invalidPortableNotebook('恢复目标回执文件大小或类型无效')
    }
    let result: Awaited<ReturnType<FilesystemPlugin['readFile']>>
    try { result = await filesystem.readFile({ path, directory, encoding: Encoding.UTF8 }) }
    catch (error) {
      if (isNotFound(error)) throw error
      throw storageUnavailable(error)
    }
    if (typeof result.data !== 'string') throw invalidPortableNotebook('恢复目标回执不是有效文本')
    assertNoDuplicateJsonKeys(result.data)
    let parsed: unknown
    try { parsed = JSON.parse(result.data) as unknown }
    catch { throw invalidPortableNotebook('恢复目标回执JSON无法解析') }
    return { record: validatePortableReceiptRecord(parsed).record }
  }

  async function readRows(snapshot: SnapshotIdentity): Promise<{ notebookRows: RawStoredRow[]; receiptRows: RawStoredRow[] }> {
    const path = notebookDirectory(root, snapshot)
    await ensureDirectory(path)
    let entries: Array<{ name: string; type: string }>
    try { entries = (await filesystem.readdir({ path, directory })).files }
    catch (error) { throw storageUnavailable(error) }
    const notebookRows: RawStoredRow[] = []
    const receiptRows: RawStoredRow[] = []
    for (const entry of entries) {
      if (entry.type !== 'file' || entry.name.startsWith('.') || !entry.name.endsWith('.json')) continue
      if (entry.name.startsWith('n')) {
        try { notebookRows.push({ key: entry.name, value: await readRecord(`${path}/${entry.name}`, snapshot) }) }
        catch (error) {
          if (error instanceof NotebookStoreError && error.code === 'storage_unavailable') throw error
          if (!isNotFound(error) && !(error instanceof NotebookValidationError)) throw storageUnavailable(error)
          notebookRows.push({ key: entry.name, readError: error })
        }
      } else if (entry.name.startsWith('r')) {
        try { receiptRows.push({ key: entry.name, value: await readReceiptRecord(`${path}/${entry.name}`, snapshot) }) }
        catch (error) {
          if (error instanceof NotebookStoreError && error.code === 'storage_unavailable') throw error
          if (!isNotFound(error) && !(error instanceof NotebookValidationError)) throw storageUnavailable(error)
          receiptRows.push({ key: entry.name, readError: error })
        }
      }
    }
    return { notebookRows, receiptRows }
  }

  async function readStrictPortableRows(
    identity: SnapshotIdentity,
    budget?: PersonalBackupExportBudget
  ): Promise<PortableNotebookRecords> {
    const path = notebookDirectory(root, identity)
    let entries: Array<{ name: string; type: string }>
    try { entries = (await filesystem.readdir({ path, directory })).files }
    catch (error) {
      if (isNotFound(error)) return { revisions: [], receipts: [] }
      throw storageUnavailable(error)
    }

    const revisions: StoredNotebookRecord[] = []
    const receipts: StoredReceiptRecord[] = []
    for (const entry of entries.sort((left, right) => left.name.localeCompare(right.name))) {
      if (entry.type === 'file' && entry.name.startsWith('.')) continue
      if (entry.type !== 'file') throw invalidPortableNotebook('未知的本机个人记录目录项')

      if (REVISION_FILENAME.test(entry.name)) {
        const candidate = await readPortableNotebookRecordAt(`${path}/${entry.name}`, identity)
        if (budget) chargeBackupRecord(budget, candidate.record)
        revisions.push(candidate.record)
      } else if (RECEIPT_FILENAME.test(entry.name)) {
        const candidate = await readPortableReceiptRecord(`${path}/${entry.name}`, identity)
        if (budget) chargeBackupRecord(budget, candidate.record)
        receipts.push(candidate.record)
      } else {
        throw invalidPortableNotebook('发现未知的本机个人记录文件，无法完整导出')
      }
    }
    return { revisions, receipts }
  }

  async function scanAllPortableRows(budget: PersonalBackupExportBudget): Promise<PortableNotebookRecords> {
    let servers: Array<{ name: string; type: string }>
    try { servers = (await filesystem.readdir({ path: root, directory })).files }
    catch (error) {
      if (isNotFound(error)) return { revisions: [], receipts: [] }
      throw storageUnavailable(error)
    }

    const revisions: StoredNotebookRecord[] = []
    const receipts: StoredReceiptRecord[] = []
    for (const server of servers.sort((left, right) => left.name.localeCompare(right.name))) {
      const serverId = normalizeNotebookUuid(server.name)
      if (server.type !== 'directory' || !serverId || server.name !== serverId) {
        throw invalidPortableNotebook('发现未知的本机个人记录来源目录，无法完整导出')
      }

      let trips: Array<{ name: string; type: string }>
      try { trips = (await filesystem.readdir({ path: `${root}/${server.name}`, directory })).files }
      catch (error) { throw storageUnavailable(error) }
      for (const trip of trips.sort((left, right) => left.name.localeCompare(right.name))) {
        const tripId = normalizeNotebookUuid(trip.name)
        if (trip.type !== 'directory' || !tripId || trip.name !== tripId) {
          throw invalidPortableNotebook('发现未知的本机个人记录行程目录，无法完整导出')
        }
        const rows = await readStrictPortableRows({ server_id: serverId, trip_id: tripId }, budget)
        revisions.push(...rows.revisions)
        receipts.push(...rows.receipts)
      }
    }
    return validatePortableRecords({ revisions, receipts })
  }

  async function readRestorePortableRows(
    identity: SnapshotIdentity,
    targetRecord: StoredNotebookRecord,
    targetPath: string,
    permit: BackupRestorePermit
  ): Promise<PortableNotebookRecords> {
    const targetKey = notebookRevisionRestoreTargetKey(targetRecord)
    await assertNotebookRestorePermit(permit, targetKey)
    const path = notebookDirectory(root, identity)
    let entries: Array<{ name: string; type: string }>
    try { entries = (await filesystem.readdir({ path, directory })).files }
    catch (error) {
      if (isNotFound(error)) return { revisions: [], receipts: [] }
      throw storageUnavailable(error)
    }

    const revisions: StoredNotebookRecord[] = []
    const receipts: StoredReceiptRecord[] = []
    let corruptTarget = false
    const targetName = targetPath.slice(targetPath.lastIndexOf('/') + 1)
    for (const entry of entries.sort((left, right) => left.name.localeCompare(right.name))) {
      if (entry.type === 'file' && entry.name.startsWith('.')) continue
      if (entry.type !== 'file') throw invalidPortableNotebook('未知的本机个人记录目录项')
      const entryPath = `${path}/${entry.name}`

      if (entry.name === targetName) {
        try {
          const candidate = await readPortableNotebookRecordAt(entryPath, identity)
          revisions.push(candidate.record)
        } catch (error) {
          if (!isRepairableNotebookCorruption(error)) throw error
          try {
            const unbound = await readPortableNotebookRecord(entryPath)
            if (!sameStoredNotebookRecord(unbound.record, targetRecord)) {
              throw conflict('恢复目标中存在其他有效个人记录，未删除或覆盖')
            }
            revisions.push(unbound.record)
          } catch (unboundError) {
            if (!isRepairableNotebookCorruption(unboundError)) throw unboundError
            corruptTarget = true
          }
        }
        continue
      }

      if (REVISION_FILENAME.test(entry.name)) {
        revisions.push((await readPortableNotebookRecordAt(entryPath, identity)).record)
      } else if (RECEIPT_FILENAME.test(entry.name)) {
        receipts.push((await readPortableReceiptRecord(entryPath, identity)).record)
      } else {
        throw invalidPortableNotebook('发现未知的本机个人记录文件，未修改现有内容')
      }
    }

    const checked = validatePortableRecords({ revisions, receipts }, false)
    assertSingleNotebookLineage(checked.revisions, assertStoredNotebookRecord(targetRecord).notebook)
    if (corruptTarget) {
      await assertNotebookRestorePermit(permit, targetKey)
      let stat: Awaited<ReturnType<FilesystemPlugin['stat']>>
      try { stat = await filesystem.stat({ path: targetPath, directory }) }
      catch (error) {
        if (isNotFound(error)) return checked
        throw storageUnavailable(error)
      }
      if (stat.type !== 'file') throw conflict('恢复目标不是本次允许修复的个人记录文件')
      try { await filesystem.deleteFile({ path: targetPath, directory }) }
      catch { throw new NotebookStoreError('storage_write_failed', '无法修复本次备份创建的半写个人记录；可继续重试') }
    }
    return checked
  }

  async function readRestorePortableReceiptRows(
    identity: SnapshotIdentity,
    targetRecord: StoredReceiptRecord,
    targetPath: string,
    permit: BackupRestorePermit
  ): Promise<PortableNotebookRecords> {
    const targetKey = notebookReceiptRestoreTargetKey(targetRecord)
    await assertNotebookRestorePermit(permit, targetKey)
    const path = notebookDirectory(root, identity)
    let entries: Array<{ name: string; type: string }>
    try { entries = (await filesystem.readdir({ path, directory })).files }
    catch (error) {
      if (isNotFound(error)) return { revisions: [], receipts: [] }
      throw storageUnavailable(error)
    }

    const revisions: StoredNotebookRecord[] = []
    const receipts: StoredReceiptRecord[] = []
    let corruptTarget = false
    const targetName = targetPath.slice(targetPath.lastIndexOf('/') + 1)
    for (const entry of entries.sort((left, right) => left.name.localeCompare(right.name))) {
      if (entry.type === 'file' && entry.name.startsWith('.')) continue
      if (entry.type !== 'file') throw invalidPortableNotebook('未知的本机个人记录目录项')
      const entryPath = `${path}/${entry.name}`
      if (entry.name === targetName) {
        try {
          const candidate = await readPortableReceiptRecord(entryPath, identity)
          receipts.push(candidate.record)
        } catch (error) {
          if (!isRepairableNotebookCorruption(error)) throw error
          try {
            const unbound = await readPortableReceiptRecordUnbound(entryPath)
            if (!sameStoredReceiptRecord(unbound.record, targetRecord)) {
              throw new NotebookStoreError('receipt_conflict', '恢复目标中存在其他有效回执，未删除或覆盖')
            }
            receipts.push(unbound.record)
          } catch (unboundError) {
            if (!isRepairableNotebookCorruption(unboundError)) throw unboundError
            corruptTarget = true
          }
        }
      } else if (REVISION_FILENAME.test(entry.name)) {
        revisions.push((await readPortableNotebookRecordAt(entryPath, identity)).record)
      } else if (RECEIPT_FILENAME.test(entry.name)) {
        receipts.push((await readPortableReceiptRecord(entryPath, identity)).record)
      } else {
        throw invalidPortableNotebook('发现未知的本机个人记录文件，未修改现有内容')
      }
    }

    const checked = validatePortableRecords({ revisions, receipts }, false)
    const targetReceipt = targetRecord.receipt
    if (!checked.revisions.some(item => {
      const notebook = assertStoredNotebookRecord(item).notebook
      return notebook.notebook_id === targetReceipt.notebook_id && notebook.revision === targetReceipt.revision &&
        item.wire.payload_sha256 === targetReceipt.payload_sha256
    })) {
      throw new NotebookStoreError('receipt_conflict', '电脑回执不对应已恢复的个人记录修订')
    }
    if (corruptTarget) {
      await assertNotebookRestorePermit(permit, targetKey)
      let stat: Awaited<ReturnType<FilesystemPlugin['stat']>>
      try { stat = await filesystem.stat({ path: targetPath, directory }) }
      catch (error) {
        if (isNotFound(error)) return checked
        throw storageUnavailable(error)
      }
      if (stat.type !== 'file') throw new NotebookStoreError('receipt_conflict', '恢复目标不是本次允许修复的回执文件')
      try { await filesystem.deleteFile({ path: targetPath, directory }) }
      catch { throw new NotebookStoreError('storage_write_failed', '无法修复本次备份创建的半写回执；可继续重试') }
    }
    return checked
  }

  async function load(snapshot: SnapshotPayload): Promise<AnalyzedState> {
    const identity = snapshotIdentity(snapshot)
    const rows = await readRows(identity)
    return analyzeRows(identity, rows.notebookRows, rows.receiptRows)
  }

  async function writeRevision(record: StoredNotebookRecord, notebook: Notebook): Promise<void> {
    const path = notebookDirectory(root, notebook)
    await ensureDirectory(path)
    const finalName = snapshotKeyForNotebook(notebook, record.wire.payload_sha256)
    const finalPath = `${path}/${finalName}`
    if (await fileExists(filesystem, finalPath, directory)) throw conflict('本机已有同修订的个人记录，未覆盖原文件')
    const stagingPath = `${path}/.${finalName}.tmp-${newStageId()}`
    const serialized = JSON.stringify(record)
    try {
      await filesystem.writeFile({ path: stagingPath, directory, data: serialized, encoding: Encoding.UTF8, recursive: true })
      const staged = await readRecord(stagingPath, notebook, false)
      assertSameRevision(staged.record, record)
      if (await fileExists(filesystem, finalPath, directory)) {
        const existing = await readRecord(finalPath, notebook)
        assertSameRevision(existing.record, record)
        await cleanupStaging(filesystem, stagingPath, directory)
        return
      }
      try { await filesystem.rename({ from: stagingPath, to: finalPath, directory, toDirectory: directory }) }
      catch (error) {
        try {
          const raced = await readRecord(finalPath, notebook)
          assertSameRevision(raced.record, record)
          await cleanupStaging(filesystem, stagingPath, directory)
          return
        } catch (readError) {
          if (!isNotFound(readError)) throw readError
          throw error
        }
      }
      const committed = await readRecord(finalPath, notebook)
      assertSameRevision(committed.record, record)
    } catch (error) {
      await cleanupStaging(filesystem, stagingPath, directory)
      if (error instanceof NotebookStoreError || error instanceof NotebookValidationError) throw error
      throw writeFailed(error)
    }
  }

  async function writeReceipt(record: StoredReceiptRecord): Promise<void> {
    const identity = { server_id: record.receipt.server_id, trip_id: record.receipt.trip_id }
    const path = notebookDirectory(root, identity)
    await ensureDirectory(path)
    const name = receiptKeyFor(record.receipt)
    const finalPath = `${path}/${name}`
    if (await fileExists(filesystem, finalPath, directory)) {
      const existing = await readReceiptRecord(finalPath, identity)
      if (!sameReceipt(existing.record.receipt, record.receipt)) throw new NotebookStoreError('receipt_conflict', '本机已有不同的同修订回执，未覆盖原文件')
      return
    }
    const stagingPath = `${path}/.${name}.tmp-${newStageId()}`
    try {
      await filesystem.writeFile({ path: stagingPath, directory, data: JSON.stringify(record), encoding: Encoding.UTF8, recursive: true })
      const staged = await readReceiptRecord(stagingPath, identity, false)
      if (!sameReceipt(staged.record.receipt, record.receipt)) throw new NotebookValidationError('invalid_receipt', '回执暂存读回不一致')
      if (await fileExists(filesystem, finalPath, directory)) {
        const existing = await readReceiptRecord(finalPath, identity)
        if (!sameReceipt(existing.record.receipt, record.receipt)) throw new NotebookStoreError('receipt_conflict', '提交前发现不同的同修订回执，未覆盖原文件')
        await cleanupStaging(filesystem, stagingPath, directory)
        return
      }
      try { await filesystem.rename({ from: stagingPath, to: finalPath, directory, toDirectory: directory }) }
      catch (error) {
        try {
          const raced = await readReceiptRecord(finalPath, identity)
          if (!sameReceipt(raced.record.receipt, record.receipt)) throw new NotebookStoreError('receipt_conflict', '本机已有不同的同修订回执，未覆盖原文件')
          await cleanupStaging(filesystem, stagingPath, directory)
          return
        } catch (readError) {
          if (!isNotFound(readError)) throw readError
          throw error
        }
      }
      const committed = await readReceiptRecord(finalPath, identity)
      if (!sameReceipt(committed.record.receipt, record.receipt)) throw new NotebookValidationError('invalid_receipt', '回执提交读回不一致')
    } catch (error) {
      await cleanupStaging(filesystem, stagingPath, directory)
      if (error instanceof NotebookStoreError || error instanceof NotebookValidationError) throw error
      throw writeFailed(error)
    }
  }

  async function restoreRevisionRecord(input: StoredNotebookRecord, permit: BackupRestorePermit): Promise<StoredNotebookRecord> {
    const checked = validatePortableNotebookRecord(input)
    const notebook = checked.notebook
    const identity = { server_id: notebook.server_id, trip_id: notebook.trip_id }
    const targetKey = notebookRevisionRestoreTargetKey(checked.record)
    await assertNotebookRestorePermit(permit, targetKey)
    return withNativeNotebookLock(async () => {
      const targetPath = `${notebookDirectory(root, notebook)}/${snapshotKeyForNotebook(notebook, checked.record.wire.payload_sha256)}`
      const existing = await readRestorePortableRows(identity, checked.record, targetPath, permit)
      assertSingleNotebookLineage(existing.revisions, notebook)
      const sameRevision = existing.revisions.find(item => {
        const value = assertStoredNotebookRecord(item).notebook
        return value.notebook_id === notebook.notebook_id && value.revision === notebook.revision
      })
      if (sameRevision) {
        if (!sameStoredNotebookRecord(sameRevision, checked.record)) {
          throw conflict('同一笔记修订已存在不同内容或保存时间，原修订未覆盖')
        }
        return sameRevision
      }

      const planned = validatePortableRecords({
        revisions: [...existing.revisions, checked.record],
        receipts: existing.receipts
      }, false)
      assertSingleNotebookLineage(planned.revisions, notebook)
      await assertNotebookRestorePermit(permit, targetKey)
      await writeRevision(checked.record, notebook)
      const saved = await readRecord(`${notebookDirectory(root, notebook)}/${snapshotKeyForNotebook(notebook, checked.record.wire.payload_sha256)}`, identity)
      if (!sameStoredNotebookRecord(saved.record, checked.record)) {
        throw new NotebookStoreError('storage_readback_failed', '恢复的个人记录提交后校验不一致')
      }
      return saved.record
    })
  }

  async function restoreReceiptRecord(input: StoredReceiptRecord, permit: BackupRestorePermit): Promise<StoredReceiptRecord> {
    const checked = validatePortableReceiptRecord(input)
    const receipt = checked.receipt
    const identity = { server_id: receipt.server_id, trip_id: receipt.trip_id }
    const targetKey = notebookReceiptRestoreTargetKey(checked.record)
    await assertNotebookRestorePermit(permit, targetKey)
    return withNativeNotebookLock(async () => {
      await assertNotebookRestorePermit(permit, targetKey)
      const targetPath = `${notebookDirectory(root, identity)}/${receiptKeyFor(receipt)}`
      const existing = await readRestorePortableReceiptRows(identity, checked.record, targetPath, permit)
      const sameRevision = existing.receipts.find(item => {
        const value = item.receipt
        return value.notebook_id === receipt.notebook_id && value.revision === receipt.revision
      })
      if (sameRevision) {
        if (!sameStoredReceiptRecord(sameRevision, checked.record)) {
          throw new NotebookStoreError('receipt_conflict', '同一笔记修订已存在不同回执，原回执未覆盖')
        }
        return sameRevision
      }
      const matchingRevision = existing.revisions.find(item => {
        const source = assertStoredNotebookRecord(item).notebook
        return source.notebook_id === receipt.notebook_id && source.revision === receipt.revision &&
          item.wire.payload_sha256 === receipt.payload_sha256
      })
      if (!matchingRevision) throw new NotebookStoreError('receipt_conflict', '电脑回执不对应已恢复的个人记录修订')
      validatePortableRecords({
        revisions: existing.revisions,
        receipts: [...existing.receipts, checked.record]
      }, false)
      await assertNotebookRestorePermit(permit, targetKey)
      await writeReceipt(checked.record)
      const saved = await readReceiptRecord(`${notebookDirectory(root, identity)}/${receiptKeyFor(receipt)}`, identity)
      if (!sameStoredReceiptRecord(saved.record, checked.record)) {
        throw new NotebookStoreError('storage_readback_failed', '恢复的电脑回执提交后校验不一致')
      }
      return saved.record
    })
  }

  return {
    read: load,
    async mutate(snapshot, expectedNotebookRevision, update) {
      const identity = snapshotIdentity(snapshot)
      return withNativeNotebookLock(async () => {
        const currentState = await load(snapshot)
        if (currentState.read_only) throw new NotebookStoreError('notebook_read_only', '个人记录存在无法安全处理的修订，已暂停写入')
        const current = currentState.notebook
        const currentRevision = current?.revision ?? 0
        if (expectedNotebookRevision !== null && expectedNotebookRevision !== currentRevision) throw conflict('个人记录已被更新，请重新读取后再编辑')
        const next = update(current)
        if (current && next === current) return currentState
        validateNextNotebook(next, current, identity)
        const wire = createWire(next)
        const record: StoredNotebookRecord = { storage_schema_version: 1, saved_at: new Date().toISOString(), wire }
        await writeRevision(record, next)
        const saved = await load(snapshot)
        if (!saved.record || saved.record.wire.payload_sha256 !== wire.payload_sha256 || saved.record.wire.payload_json !== wire.payload_json) {
          throw new NotebookStoreError('storage_readback_failed', '本机个人记录提交后校验不一致')
        }
        return saved
      })
    },
    async saveReceipt(snapshot, input) {
      const identity = snapshotIdentity(snapshot)
      const receipt = assertReceipt(input, identity)
      return withNativeNotebookLock(async () => {
        const state = await load(snapshot)
        if (state.read_only || !state.notebook) throw new NotebookStoreError('notebook_read_only', '没有可与回执匹配的本机个人记录')
        const matching = state.candidates.find(candidate =>
          candidate.notebook.notebook_id === receipt.notebook_id &&
          candidate.notebook.revision === receipt.revision &&
          candidate.record.wire.payload_sha256 === receipt.payload_sha256
        )
        if (!matching) throw new NotebookStoreError('receipt_conflict', '电脑回执不对应本机已提交的个人记录修订')
        const stored: StoredReceiptRecord = { storage_schema_version: 1, receipt }
        await writeReceipt(stored)
        const saved = await load(snapshot)
        if (saved.receipt && sameReceipt(saved.receipt, receipt) && saved.receipt.revision === receipt.revision) return saved
        throw new NotebookStoreError('storage_readback_failed', '回执已收到，但本机确认未能保存；可以重试')
      })
    },
    async exportAll(budget = createBackupExportBudget()) {
      return scanAllPortableRows(budget)
    },
    restoreRevision: restoreRevisionRecord,
    restoreReceipt: restoreReceiptRecord
  }
}

export function createIndexedDbNotebookStore(options: { databaseName?: string } = {}): NotebookStore {
  const databaseName = options.databaseName ?? NOTEBOOK_DATABASE_NAME
  let databasePromise: Promise<IDBDatabase> | null = null

  function openDatabase(): Promise<IDBDatabase> {
    if (databasePromise) return databasePromise
    const opening = new Promise<IDBDatabase>((resolve, reject) => {
      const request = indexedDB.open(databaseName, NOTEBOOK_DATABASE_VERSION)
      request.onupgradeneeded = () => {
        const database = request.result
        if (!database.objectStoreNames.contains(NOTEBOOK_REVISION_STORE)) database.createObjectStore(NOTEBOOK_REVISION_STORE)
        if (!database.objectStoreNames.contains(NOTEBOOK_RECEIPT_STORE)) database.createObjectStore(NOTEBOOK_RECEIPT_STORE)
      }
      request.onsuccess = () => resolve(request.result)
      request.onerror = () => reject(storageUnavailable(request.error))
      request.onblocked = () => reject(new NotebookStoreError('storage_unavailable', '个人记录存储被其他页面占用'))
    })
    databasePromise = opening.catch(error => {
      databasePromise = null
      throw error
    })
    return databasePromise
  }

  function readRows(storeName: string, prefix: string): Promise<RawStoredRow[]> {
    return openDatabase().then(database => new Promise((resolve, reject) => {
      let transaction: IDBTransaction
      try { transaction = database.transaction(storeName, 'readonly') }
      catch (error) { reject(storageUnavailable(error)); return }
      const rows: RawStoredRow[] = []
      const request = transaction.objectStore(storeName).openCursor(IDBKeyRange.bound(prefix, `${prefix}\uffff`))
      request.onsuccess = () => {
        const cursor = request.result
        if (!cursor) return
        if (typeof cursor.key === 'string') rows.push({ key: cursor.key, value: cursor.value })
        cursor.continue()
      }
      request.onerror = () => reject(storageUnavailable(request.error))
      transaction.oncomplete = () => resolve(rows)
      transaction.onerror = () => reject(storageUnavailable(transaction.error))
      transaction.onabort = () => reject(storageUnavailable(transaction.error))
    }))
  }

  async function load(snapshot: SnapshotPayload): Promise<AnalyzedState> {
    const identity = snapshotIdentity(snapshot)
    const prefix = notebookPrefix(identity)
    const [notebookRows, receiptRows] = await Promise.all([
      readRows(NOTEBOOK_REVISION_STORE, prefix),
      readRows(NOTEBOOK_RECEIPT_STORE, prefix)
    ])
    return analyzeRows(identity, notebookRows, receiptRows)
  }

  async function mutateInTransaction(snapshot: SnapshotPayload, expectedRevision: number | null, update: (current: Notebook | null) => Notebook): Promise<StoredNotebookRecord | null> {
    const identity = snapshotIdentity(snapshot)
    const prefix = notebookPrefix(identity)
    const database = await openDatabase()
    return new Promise<StoredNotebookRecord | null>((resolve, reject) => {
      let transaction: IDBTransaction
      try { transaction = database.transaction(NOTEBOOK_REVISION_STORE, 'readwrite') }
      catch (error) { reject(storageUnavailable(error)); return }
      const store = transaction.objectStore(NOTEBOOK_REVISION_STORE)
      const rows: RawStoredRow[] = []
      let failure: Error | null = null
      let committedRecord: StoredNotebookRecord | null = null
      const request = store.openCursor(IDBKeyRange.bound(prefix, `${prefix}\uffff`))
      request.onsuccess = () => {
        const cursor = request.result
        if (cursor) {
          if (typeof cursor.key === 'string') rows.push({ key: cursor.key, value: cursor.value })
          cursor.continue()
          return
        }
        try {
          const state = analyzeRows(identity, rows, [])
          if (state.read_only) throw new NotebookStoreError('notebook_read_only', '个人记录存在无法安全处理的修订，已暂停写入')
          const current = state.notebook
          const currentRevision = current?.revision ?? 0
          if (expectedRevision !== null && expectedRevision !== currentRevision) throw conflict('个人记录已被更新，请重新读取后再编辑')
          const next = update(current)
          if (current && next === current) return
          validateNextNotebook(next, current, identity)
          committedRecord = {
            storage_schema_version: 1,
            saved_at: new Date().toISOString(),
            wire: createWire(next)
          }
          const addRequest = store.add(committedRecord, notebookIdbKey(next, committedRecord.wire.payload_sha256))
          addRequest.onerror = () => {
            failure = addRequest.error?.name === 'ConstraintError'
              ? conflict('个人记录修订已存在，未覆盖原内容')
              : storageUnavailable(addRequest.error)
            transaction.abort()
          }
        } catch (error) {
          failure = error instanceof Error ? error : new NotebookStoreError('storage_write_failed', '个人记录写入失败')
          transaction.abort()
        }
      }
      request.onerror = () => {
        failure = storageUnavailable(request.error)
        transaction.abort()
      }
      transaction.oncomplete = () => resolve(committedRecord)
      transaction.onerror = () => reject(failure || storageUnavailable(transaction.error))
      transaction.onabort = () => reject(failure || storageUnavailable(transaction.error))
    })
  }

  async function saveReceiptInTransaction(snapshot: SnapshotPayload, receipt: Receipt): Promise<void> {
    const identity = snapshotIdentity(snapshot)
    const database = await openDatabase()
    await new Promise<void>((resolve, reject) => {
      let transaction: IDBTransaction
      try { transaction = database.transaction([NOTEBOOK_REVISION_STORE, NOTEBOOK_RECEIPT_STORE], 'readwrite') }
      catch (error) { reject(storageUnavailable(error)); return }
      const notebookStore = transaction.objectStore(NOTEBOOK_REVISION_STORE)
      const receiptStore = transaction.objectStore(NOTEBOOK_RECEIPT_STORE)
      const notebookKey = notebookIdbKeyParts(identity, receipt.notebook_id, receipt.revision, receipt.payload_sha256)
      const receiptKey = receiptIdbKey(receipt)
      const notebookRequest = notebookStore.get(notebookKey)
      const receiptRequest = receiptStore.get(receiptKey)
      let failure: Error | null = null
      let notebookChecked = false
      let receiptChecked = false
      const maybePersist = () => {
        if (!notebookChecked || !receiptChecked || failure) return
        try {
          const existingRecord = assertStoredNotebookRecord(notebookRequest.result, {
            ...identity,
            notebook_id: receipt.notebook_id,
            revision: receipt.revision,
            payload_sha256: receipt.payload_sha256
          })
          if (existingRecord.notebook.notebook_id !== receipt.notebook_id) throw new NotebookStoreError('receipt_conflict', '回执的笔记本身份不匹配')
          if (receiptRequest.result !== undefined) {
            const existing = assertStoredReceiptRecord(receiptRequest.result, {
              ...identity,
              notebook_id: receipt.notebook_id,
              revision: receipt.revision,
              payload_sha256: receipt.payload_sha256
            })
            if (!sameReceipt(existing.receipt, receipt)) throw new NotebookStoreError('receipt_conflict', '本机已有不同的同修订回执')
            return
          }
          receiptStore.add({ storage_schema_version: 1, receipt }, receiptKey)
        } catch (error) {
          failure = error instanceof Error ? error : new NotebookStoreError('receipt_conflict', '电脑回执与本机修订不匹配')
          transaction.abort()
        }
      }
      notebookRequest.onsuccess = () => { notebookChecked = true; maybePersist() }
      notebookRequest.onerror = () => { failure = storageUnavailable(notebookRequest.error); transaction.abort() }
      receiptRequest.onsuccess = () => { receiptChecked = true; maybePersist() }
      receiptRequest.onerror = () => { failure = storageUnavailable(receiptRequest.error); transaction.abort() }
      transaction.oncomplete = () => resolve()
      transaction.onerror = () => reject(failure || storageUnavailable(transaction.error))
      transaction.onabort = () => reject(failure || storageUnavailable(transaction.error))
    })
  }

  function readAllPortableRows(budget: PersonalBackupExportBudget): Promise<PortableNotebookRecords> {
    return openDatabase().then(database => new Promise<PortableNotebookRecords>((resolve, reject) => {
      let transaction: IDBTransaction
      try { transaction = database.transaction([NOTEBOOK_REVISION_STORE, NOTEBOOK_RECEIPT_STORE], 'readonly') }
      catch (error) { reject(storageUnavailable(error)); return }

      const revisions: StoredNotebookRecord[] = []
      const receipts: StoredReceiptRecord[] = []
      let failure: Error | null = null
      let aborting = false
      const abortWith = (error: Error) => {
        failure ??= error
        if (aborting) return
        aborting = true
        try { transaction.abort() } catch { /* Transaction may already be inactive. */ }
      }
      const scan = (storeName: string) => {
        let request: IDBRequest<IDBCursorWithValue | null>
        try { request = transaction.objectStore(storeName).openCursor() }
        catch (error) { abortWith(storageUnavailable(error)); return }
        request.onsuccess = () => {
          if (failure) return
          const cursor = request.result
          if (!cursor) return
          try {
            if (typeof cursor.key !== 'string') throw invalidPortableNotebook('个人记录索引类型未知，无法完整导出')
            if (storeName === NOTEBOOK_REVISION_STORE) {
              const { record, notebook } = validatePortableNotebookRecord(cursor.value)
              if (cursor.key !== notebookIdbKey(notebook, record.wire.payload_sha256)) {
                throw invalidPortableNotebook('个人记录索引与原始内容不匹配，无法完整导出')
              }
              chargeBackupRecord(budget, record)
              revisions.push(record)
            } else {
              const { record, receipt } = validatePortableReceiptRecord(cursor.value)
              if (cursor.key !== receiptIdbKey(receipt)) {
                throw invalidPortableNotebook('电脑回执索引与内容不匹配，无法完整导出')
              }
              chargeBackupRecord(budget, record)
              receipts.push(record)
            }
            cursor.continue()
          } catch (error) {
            abortWith(error instanceof Error ? error : invalidPortableNotebook('个人记录无法完整导出'))
          }
        }
        request.onerror = () => {
          abortWith(storageUnavailable(request.error))
        }
      }

      scan(NOTEBOOK_REVISION_STORE)
      scan(NOTEBOOK_RECEIPT_STORE)
      transaction.oncomplete = () => {
        try { resolve(validatePortableRecords({ revisions, receipts })) }
        catch (error) { reject(error) }
      }
      transaction.onerror = () => reject(failure || storageUnavailable(transaction.error))
      transaction.onabort = () => reject(failure || storageUnavailable(transaction.error))
    }))
  }

  function scanTripRowsInTransaction(
    transaction: IDBTransaction,
    identity: SnapshotIdentity,
    onComplete: (rows: PortableNotebookRecords) => void,
    onFailure: (error: Error) => void
  ): void {
    const rows: PortableNotebookRecords = { revisions: [], receipts: [] }
    let remaining = 2
    let failed = false
    const finishOne = () => {
      remaining -= 1
      if (remaining === 0 && !failed) onComplete(rows)
    }
    const fail = (error: unknown) => {
      if (failed) return
      failed = true
      const checkedError = error instanceof Error ? error : invalidPortableNotebook('个人记录无法安全恢复')
      onFailure(checkedError)
      try { transaction.abort() } catch { /* Transaction may already be inactive. */ }
    }
    const scan = (storeName: string) => {
      let request: IDBRequest<IDBCursorWithValue | null>
      try { request = transaction.objectStore(storeName).openCursor(IDBKeyRange.bound(notebookPrefix(identity), `${notebookPrefix(identity)}\uffff`)) }
      catch (error) { fail(storageUnavailable(error)); return }
      request.onsuccess = () => {
        if (failed) return
        const cursor = request.result
        if (!cursor) { finishOne(); return }
        try {
          if (typeof cursor.key !== 'string') throw invalidPortableNotebook('个人记录索引类型未知')
          if (storeName === NOTEBOOK_REVISION_STORE) {
            const { record, notebook } = validatePortableNotebookRecord(cursor.value)
            if (notebook.server_id !== identity.server_id || notebook.trip_id !== identity.trip_id ||
              cursor.key !== notebookIdbKey(notebook, record.wire.payload_sha256)) {
              throw invalidPortableNotebook('个人记录索引与来源不匹配')
            }
            rows.revisions.push(record)
          } else {
            const { record, receipt } = validatePortableReceiptRecord(cursor.value)
            if (receipt.server_id !== identity.server_id || receipt.trip_id !== identity.trip_id ||
              cursor.key !== receiptIdbKey(receipt)) {
              throw invalidPortableNotebook('电脑回执索引与来源不匹配')
            }
            rows.receipts.push(record)
          }
          cursor.continue()
        } catch (error) { fail(error) }
      }
      request.onerror = () => fail(storageUnavailable(request.error))
    }
    scan(NOTEBOOK_REVISION_STORE)
    scan(NOTEBOOK_RECEIPT_STORE)
  }

  async function restoreRevisionInTransaction(record: StoredNotebookRecord, notebook: Notebook, permit: BackupRestorePermit): Promise<StoredNotebookRecord> {
    const identity = { server_id: notebook.server_id, trip_id: notebook.trip_id }
    const key = notebookIdbKey(notebook, record.wire.payload_sha256)
    await assertNotebookRestorePermit(permit, notebookRevisionRestoreTargetKey(record))
    let existingOrIncoming = record
    await new Promise<void>((resolve, reject) => {
      openDatabase().then(database => {
        let transaction: IDBTransaction
        try { transaction = database.transaction([NOTEBOOK_REVISION_STORE, NOTEBOOK_RECEIPT_STORE], 'readwrite') }
        catch (error) { reject(storageUnavailable(error)); return }
        let failure: Error | null = null
        scanTripRowsInTransaction(transaction, identity, rows => {
          try {
            const checkedRows = validatePortableRecords(rows, false)
            assertSingleNotebookLineage(checkedRows.revisions, notebook)
            const sameRevision = checkedRows.revisions.find(item => {
              const current = assertStoredNotebookRecord(item).notebook
              return current.notebook_id === notebook.notebook_id && current.revision === notebook.revision
            })
            if (sameRevision) {
              if (!sameStoredNotebookRecord(sameRevision, record)) {
                throw conflict('同一笔记修订已存在不同内容或保存时间，原修订未覆盖')
              }
              existingOrIncoming = sameRevision
              return
            }
            const planned = validatePortableRecords({
              revisions: [...checkedRows.revisions, record],
              receipts: checkedRows.receipts
            }, false)
            assertSingleNotebookLineage(planned.revisions, notebook)
            const request = transaction.objectStore(NOTEBOOK_REVISION_STORE).add(record, key)
            request.onerror = () => {
              failure = request.error?.name === 'ConstraintError'
                ? conflict('个人记录修订已存在，未覆盖原内容')
                : storageUnavailable(request.error)
              try { transaction.abort() } catch { /* Transaction may already be inactive. */ }
            }
          } catch (error) {
            failure = error instanceof Error ? error : invalidPortableNotebook('个人记录无法安全恢复')
            try { transaction.abort() } catch { /* Transaction may already be inactive. */ }
          }
        }, error => { failure = error })
        transaction.oncomplete = () => resolve()
        transaction.onerror = () => reject(failure || storageUnavailable(transaction.error))
        transaction.onabort = () => reject(failure || storageUnavailable(transaction.error))
      }).catch(reject)
    })
    const saved = await readNotebookByKey(identity, key)
    if (!sameStoredNotebookRecord(saved, existingOrIncoming)) {
      throw new NotebookStoreError('storage_readback_failed', '恢复的个人记录提交后校验不一致')
    }
    return saved
  }

  async function restoreReceiptInTransaction(record: StoredReceiptRecord, permit: BackupRestorePermit): Promise<StoredReceiptRecord> {
    const receipt = record.receipt
    const identity = { server_id: receipt.server_id, trip_id: receipt.trip_id }
    const key = receiptIdbKey(receipt)
    await assertNotebookRestorePermit(permit, notebookReceiptRestoreTargetKey(record))
    let existingOrIncoming = record
    await new Promise<void>((resolve, reject) => {
      openDatabase().then(database => {
        let transaction: IDBTransaction
        try { transaction = database.transaction([NOTEBOOK_REVISION_STORE, NOTEBOOK_RECEIPT_STORE], 'readwrite') }
        catch (error) { reject(storageUnavailable(error)); return }
        let failure: Error | null = null
        scanTripRowsInTransaction(transaction, identity, rows => {
          try {
            const checkedRows = validatePortableRecords(rows, false)
            const matchingRevision = checkedRows.revisions.find(item => {
              const notebook = assertStoredNotebookRecord(item).notebook
              return notebook.notebook_id === receipt.notebook_id && notebook.revision === receipt.revision &&
                item.wire.payload_sha256 === receipt.payload_sha256
            })
            if (!matchingRevision) throw new NotebookStoreError('receipt_conflict', '电脑回执不对应已恢复的个人记录修订')
            const sameRevision = checkedRows.receipts.find(item =>
              item.receipt.notebook_id === receipt.notebook_id && item.receipt.revision === receipt.revision
            )
            if (sameRevision) {
              if (!sameStoredReceiptRecord(sameRevision, record)) {
                throw new NotebookStoreError('receipt_conflict', '同一笔记修订已存在不同回执，原回执未覆盖')
              }
              existingOrIncoming = sameRevision
              return
            }
            validatePortableRecords({
              revisions: checkedRows.revisions,
              receipts: [...checkedRows.receipts, record]
            }, false)
            const request = transaction.objectStore(NOTEBOOK_RECEIPT_STORE).add(record, key)
            request.onerror = () => {
              failure = request.error?.name === 'ConstraintError'
                ? new NotebookStoreError('receipt_conflict', '电脑回执已存在且内容不同，原回执未覆盖')
                : storageUnavailable(request.error)
              try { transaction.abort() } catch { /* Transaction may already be inactive. */ }
            }
          } catch (error) {
            failure = error instanceof Error ? error : new NotebookStoreError('receipt_conflict', '电脑回执无法安全恢复')
            try { transaction.abort() } catch { /* Transaction may already be inactive. */ }
          }
        }, error => { failure = error })
        transaction.oncomplete = () => resolve()
        transaction.onerror = () => reject(failure || storageUnavailable(transaction.error))
        transaction.onabort = () => reject(failure || storageUnavailable(transaction.error))
      }).catch(reject)
    })
    const saved = await readReceiptByKey(identity, key)
    if (!sameStoredReceiptRecord(saved, existingOrIncoming)) {
      throw new NotebookStoreError('storage_readback_failed', '恢复的电脑回执提交后校验不一致')
    }
    return saved
  }

  function readNotebookByKey(identity: SnapshotIdentity, key: string): Promise<StoredNotebookRecord> {
    return openDatabase().then(database => new Promise((resolve, reject) => {
      let transaction: IDBTransaction
      try { transaction = database.transaction(NOTEBOOK_REVISION_STORE, 'readonly') }
      catch (error) { reject(storageUnavailable(error)); return }
      const request = transaction.objectStore(NOTEBOOK_REVISION_STORE).get(key)
      let result: StoredNotebookRecord | null = null
      request.onsuccess = () => {
        try {
          const checked = validatePortableNotebookRecord(request.result)
          if (checked.notebook.server_id !== identity.server_id || checked.notebook.trip_id !== identity.trip_id ||
            key !== notebookIdbKey(checked.notebook, checked.record.wire.payload_sha256)) {
            throw invalidPortableNotebook('恢复的个人记录索引与内容不匹配')
          }
          result = checked.record
        } catch (error) { reject(error) }
      }
      request.onerror = () => reject(storageUnavailable(request.error))
      transaction.oncomplete = () => {
        if (!result) reject(new NotebookStoreError('storage_readback_failed', '恢复的个人记录提交后无法读回'))
        else resolve(result)
      }
      transaction.onerror = () => reject(storageUnavailable(transaction.error))
      transaction.onabort = () => reject(storageUnavailable(transaction.error))
    }))
  }

  function readReceiptByKey(identity: SnapshotIdentity, key: string): Promise<StoredReceiptRecord> {
    return openDatabase().then(database => new Promise((resolve, reject) => {
      let transaction: IDBTransaction
      try { transaction = database.transaction(NOTEBOOK_RECEIPT_STORE, 'readonly') }
      catch (error) { reject(storageUnavailable(error)); return }
      const request = transaction.objectStore(NOTEBOOK_RECEIPT_STORE).get(key)
      let result: StoredReceiptRecord | null = null
      request.onsuccess = () => {
        try {
          const checked = validatePortableReceiptRecord(request.result)
          if (checked.receipt.server_id !== identity.server_id || checked.receipt.trip_id !== identity.trip_id ||
            key !== receiptIdbKey(checked.receipt)) {
            throw invalidPortableNotebook('恢复的电脑回执索引与内容不匹配')
          }
          result = checked.record
        } catch (error) { reject(error) }
      }
      request.onerror = () => reject(storageUnavailable(request.error))
      transaction.oncomplete = () => {
        if (!result) reject(new NotebookStoreError('storage_readback_failed', '恢复的电脑回执提交后无法读回'))
        else resolve(result)
      }
      transaction.onerror = () => reject(storageUnavailable(transaction.error))
      transaction.onabort = () => reject(storageUnavailable(transaction.error))
    }))
  }

  return {
    read: load,
    async mutate(snapshot, expectedRevision, update) {
      const committed = await mutateInTransaction(snapshot, expectedRevision, update)
      const state = await load(snapshot)
      if (committed && !state.candidates.some(candidate =>
        candidate.record.wire.payload_sha256 === committed.wire.payload_sha256 &&
        candidate.record.wire.payload_json === committed.wire.payload_json
      )) throw new NotebookStoreError('storage_readback_failed', '本机个人记录提交后无法读回')
      return state
    },
    async saveReceipt(snapshot, input) {
      const identity = snapshotIdentity(snapshot)
      const receipt = assertReceipt(input, identity)
      await saveReceiptInTransaction(snapshot, receipt)
      const state = await load(snapshot)
      if (!state.receipt || !sameReceipt(state.receipt, receipt)) throw new NotebookStoreError('storage_readback_failed', '回执已收到，但本机确认未能保存；可以重试')
      return state
    },
    exportAll(budget = createBackupExportBudget()) {
      return readAllPortableRows(budget)
    },
    async restoreRevision(input, permit) {
      const { record, notebook } = validatePortableNotebookRecord(input)
      return restoreRevisionInTransaction(record, notebook, permit)
    },
    async restoreReceipt(input, permit) {
      const { record } = validatePortableReceiptRecord(input)
      return restoreReceiptInTransaction(record, permit)
    }
  }
}

function analyzeRows(identity: SnapshotIdentity, notebookRows: RawStoredRow[], receiptRows: RawStoredRow[]): AnalyzedState {
  const valid: NotebookCandidate[] = []
  const invalidRevisions: Array<{ revision: number | null }> = []
  for (const row of notebookRows) {
    try {
      if (row.readError) throw row.readError
      const candidate = asNotebookCandidate(row.value, identity)
      if (!rowKeyMatches(row.key, snapshotKeyForNotebook(candidate.notebook, candidate.record.wire.payload_sha256))) {
        invalidRevisions.push({ revision: filenameRevision(row.key, 'n') })
        continue
      }
      valid.push(candidate)
    } catch (error) {
      invalidRevisions.push({ revision: filenameRevision(row.key, 'n') })
    }
  }

  const notebookIds = new Set(valid.map(item => item.notebook.notebook_id))
  const byRevision = new Map<number, Set<string>>()
  for (const candidate of valid) {
    const hashes = byRevision.get(candidate.notebook.revision) ?? new Set<string>()
    hashes.add(candidate.record.wire.payload_sha256)
    byRevision.set(candidate.notebook.revision, hashes)
  }
  const latest = valid.reduce<NotebookCandidate | null>((best, candidate) =>
    !best || candidate.notebook.revision > best.notebook.revision ||
      (candidate.notebook.revision === best.notebook.revision && Date.parse(candidate.record.saved_at) > Date.parse(best.record.saved_at))
      ? candidate
      : best, null)
  const hasRevisionConflict = [...byRevision.values()].some(hashes => hashes.size > 1)
  const unknownRevision = invalidRevisions.some(item => item.revision === null)
  const invalidAtOrAfterLatest = invalidRevisions.some(item =>
    item.revision === null || !latest || item.revision >= latest.notebook.revision
  )
  const ambiguousLineage = notebookIds.size > 1 || hasRevisionConflict
  const readOnly = ambiguousLineage || unknownRevision || invalidAtOrAfterLatest

  const candidates: NotebookCandidate[] = valid.filter(candidate => notebookIds.size === 1 && candidate.notebook.notebook_id === latest?.notebook.notebook_id)
  const receiptResults: ReceiptCandidate[] = []
  let invalidReceipt = false
  for (const row of receiptRows) {
    try {
      if (row.readError) throw row.readError
      const candidate = asReceiptCandidate(row.value, identity)
      const receipt = candidate.record.receipt
      if (!rowKeyMatches(row.key, receiptKeyFor(receipt))) { invalidReceipt = true; continue }
      const matchingNotebook = candidates.some(notebook =>
        notebook.notebook.notebook_id === receipt.notebook_id &&
        notebook.notebook.revision === receipt.revision &&
        notebook.record.wire.payload_sha256 === receipt.payload_sha256
      )
      if (!matchingNotebook || receipt.server_id !== identity.server_id || receipt.trip_id !== identity.trip_id) {
        invalidReceipt = true
        continue
      }
      receiptResults.push(candidate)
    } catch {
      invalidReceipt = true
    }
  }
  const receiptByRevision = new Map<number, Set<string>>()
  for (const candidate of receiptResults) {
    const set = receiptByRevision.get(candidate.record.receipt.revision) ?? new Set<string>()
    set.add(`${candidate.record.receipt.payload_sha256}/${candidate.record.receipt.receipt_id}`)
    receiptByRevision.set(candidate.record.receipt.revision, set)
  }
  const receiptConflict = [...receiptByRevision.values()].some(set => set.size > 1)
  const selectedReceipt = receiptConflict ? null : receiptResults.reduce<Receipt | null>((best, candidate) => {
    const current = candidate.record.receipt
    return !best || current.revision > best.revision ||
      (current.revision === best.revision && Date.parse(current.received_at) > Date.parse(best.received_at))
      ? current
      : best
  }, null)
  const record = latest?.record ?? null
  const notebook = latest?.notebook ?? null
  let warning: string | null = null
  if (ambiguousLineage) warning = '发现冲突的个人记录修订，已暂停该笔记本编辑。'
  else if (readOnly && notebook) warning = '发现较新或无法识别的个人记录修订，已暂停该笔记本编辑。'
  else if (readOnly) warning = '发现无法读取的个人记录，已暂停该笔记本编辑。'
  else if (invalidRevisions.length > 0) warning = '部分旧个人记录无法读取，已保留最新可读修订。'
  else if (invalidReceipt || receiptConflict) warning = '电脑备份回执无法与本机修订匹配，尚未显示为已备份。'
  const backedUp = !!record && !!selectedReceipt &&
    selectedReceipt.notebook_id === notebook?.notebook_id &&
    selectedReceipt.revision === notebook?.revision &&
    selectedReceipt.payload_sha256 === record.wire.payload_sha256

  return {
    record,
    notebook,
    receipt: selectedReceipt,
    read_only: readOnly,
    warning,
    is_current_revision_backed_up: backedUp,
    candidates
  }
}

function validatePortableNotebookRecord(input: unknown): { record: StoredNotebookRecord; notebook: Notebook } {
  try {
    if (input && typeof input === 'object' && !Array.isArray(input)) {
      const wire = (input as Record<string, unknown>).wire
      if (wire && typeof wire === 'object' && !Array.isArray(wire)) {
        const payloadJson = (wire as Record<string, unknown>).payload_json
        if (typeof payloadJson === 'string') assertNoDuplicateJsonKeys(payloadJson)
      }
    }
    return assertStoredNotebookRecord(input)
  }
  catch (error) {
    if (error instanceof NotebookValidationError) {
      if (error.code === 'unsupported_schema') throw error
      throw invalidPortableNotebook(error.message)
    }
    throw error
  }
}

function validatePortableReceiptRecord(input: unknown): { record: StoredReceiptRecord; receipt: Receipt } {
  try {
    const record = assertStoredReceiptRecord(input)
    return { record, receipt: record.receipt }
  } catch (error) {
    if (error instanceof NotebookValidationError) throw new NotebookStoreError('receipt_conflict', error.message)
    throw error
  }
}

function validatePortableRecords(
  input: PortableNotebookRecords,
  requireContiguousRevisions = true
): PortableNotebookRecords {
  const revisions: StoredNotebookRecord[] = []
  const revisionByIdentity = new Map<string, StoredNotebookRecord>()
  const notebookByTrip = new Map<string, string>()
  const revisionsByTrip = new Map<string, number[]>()

  for (const untrusted of input.revisions) {
    const { record, notebook } = validatePortableNotebookRecord(untrusted)
    const tripKey = `${notebook.server_id}/${notebook.trip_id}`
    const priorNotebookId = notebookByTrip.get(tripKey)
    if (priorNotebookId && priorNotebookId !== notebook.notebook_id) {
      throw invalidPortableNotebook('同一行程存在多个笔记本谱系，无法安全导出')
    }
    notebookByTrip.set(tripKey, notebook.notebook_id)

    const revisionKey = `${tripKey}/${notebook.notebook_id}/${notebook.revision}`
    if (revisionByIdentity.has(revisionKey)) throw invalidPortableNotebook('发现重复的个人记录修订，无法安全导出')
    revisionByIdentity.set(revisionKey, record)
    revisions.push(record)
    const tripRevisions = revisionsByTrip.get(tripKey) ?? []
    tripRevisions.push(notebook.revision)
    revisionsByTrip.set(tripKey, tripRevisions)
  }

  if (requireContiguousRevisions) {
    for (const [tripKey, values] of revisionsByTrip) {
      const ordered = [...values].sort((left, right) => left - right)
      if (ordered.some((revision, index) => revision !== index + 1)) {
        throw invalidPortableNotebook(`个人记录历史不完整，无法安全导出：${tripKey}`)
      }
    }
  }

  const receipts: StoredReceiptRecord[] = []
  const receiptByRevision = new Map<string, StoredReceiptRecord>()
  for (const untrusted of input.receipts) {
    const { record, receipt } = validatePortableReceiptRecord(untrusted)
    const tripKey = `${receipt.server_id}/${receipt.trip_id}`
    const revisionKey = `${tripKey}/${receipt.notebook_id}/${receipt.revision}`
    const matchingRevision = revisionByIdentity.get(revisionKey)
    if (!matchingRevision || matchingRevision.wire.payload_sha256 !== receipt.payload_sha256) {
      throw invalidPortableNotebook('发现孤立或不匹配的个人记录回执，无法安全导出')
    }
    if (receiptByRevision.has(revisionKey)) throw invalidPortableNotebook('发现重复的个人记录回执，无法安全导出')
    receiptByRevision.set(revisionKey, record)
    receipts.push(record)
  }

  revisions.sort(compareStoredNotebookRecords)
  receipts.sort(compareStoredReceiptRecords)
  return { revisions, receipts }
}

function assertSingleNotebookLineage(revisions: StoredNotebookRecord[], expected: Notebook): void {
  for (const record of revisions) {
    const notebook = assertStoredNotebookRecord(record).notebook
    if (notebook.server_id === expected.server_id && notebook.trip_id === expected.trip_id && notebook.notebook_id !== expected.notebook_id) {
      throw conflict('当前行程已存在另一份个人记录谱系，未合并或覆盖')
    }
  }
}

function sameStoredNotebookRecord(left: StoredNotebookRecord, right: StoredNotebookRecord): boolean {
  return left.storage_schema_version === right.storage_schema_version &&
    left.saved_at === right.saved_at &&
    left.wire.schema_version === right.wire.schema_version &&
    left.wire.payload_json === right.wire.payload_json &&
    left.wire.payload_sha256 === right.wire.payload_sha256
}

function sameStoredReceiptRecord(left: StoredReceiptRecord, right: StoredReceiptRecord): boolean {
  return left.storage_schema_version === right.storage_schema_version && sameReceipt(left.receipt, right.receipt)
}

function compareStoredNotebookRecords(left: StoredNotebookRecord, right: StoredNotebookRecord): number {
  const leftNotebook = assertStoredNotebookRecord(left).notebook
  const rightNotebook = assertStoredNotebookRecord(right).notebook
  return leftNotebook.server_id.localeCompare(rightNotebook.server_id) ||
    leftNotebook.trip_id.localeCompare(rightNotebook.trip_id) ||
    leftNotebook.notebook_id.localeCompare(rightNotebook.notebook_id) ||
    leftNotebook.revision - rightNotebook.revision
}

function compareStoredReceiptRecords(left: StoredReceiptRecord, right: StoredReceiptRecord): number {
  return left.receipt.server_id.localeCompare(right.receipt.server_id) ||
    left.receipt.trip_id.localeCompare(right.receipt.trip_id) ||
    left.receipt.notebook_id.localeCompare(right.receipt.notebook_id) ||
    left.receipt.revision - right.receipt.revision
}

function invalidPortableNotebook(message: string): NotebookStoreError {
  return new NotebookStoreError('invalid_notebook', message)
}

async function assertNotebookRestorePermit(permit: BackupRestorePermit, targetKey: string): Promise<void> {
  if (!permit || permit.target_key !== targetKey ||
    normalizeNotebookUuid(permit.backup_id) !== permit.backup_id || !/^[0-9a-f]{64}$/.test(permit.payload_sha256)) {
    throw new NotebookStoreError('restore_not_allowed', '当前备份恢复目标未获允许')
  }
  let current = false
  try { current = await permit.isCurrent() }
  catch { current = false }
  if (!current) throw new NotebookStoreError('restore_not_allowed', '当前备份恢复目标已变化，未修改个人记录')
}

function isRepairableNotebookCorruption(error: unknown): boolean {
  if (error instanceof NotebookValidationError) return error.code !== 'unsupported_schema' && error.code !== 'wrong_source'
  if (error instanceof BackupValidationError) return error.code !== 'unsupported_schema'
  return error instanceof NotebookStoreError && error.code === 'invalid_notebook'
}

function asNotebookCandidate(input: unknown, identity: SnapshotIdentity): NotebookCandidate {
  if (!input || typeof input !== 'object') throw new NotebookValidationError('invalid_notebook', '本机个人记录无法读取')
  const value = input as Record<string, unknown>
  if (value.record && value.notebook) {
    const checked = assertStoredNotebookRecord(value.record, identity)
    return { record: checked.record, notebook: checked.notebook }
  }
  const checked = assertStoredNotebookRecord(input, identity)
  return { record: checked.record, notebook: checked.notebook }
}

function asReceiptCandidate(input: unknown, identity: SnapshotIdentity): ReceiptCandidate {
  if (!input || typeof input !== 'object') throw new NotebookValidationError('invalid_receipt', '本机回执无法读取')
  const value = input as Record<string, unknown>
  const checked = assertStoredReceiptRecord(value.record ?? input, identity)
  return { record: checked }
}

function rowKeyMatches(key: string, filename: string): boolean {
  const name = key.slice(key.lastIndexOf('/') + 1)
  return name === filename || name === filename.replace(/\.json$/i, '')
}

type SnapshotIdentity = { server_id: string; trip_id: string }

function snapshotIdentity(snapshot: SnapshotPayload): SnapshotIdentity {
  const serverId = normalizeNotebookUuid(snapshot.server_id)
  const tripId = normalizeNotebookUuid(snapshot.trip_id)
  if (!serverId || !tripId) throw new NotebookStoreError('invalid_notebook', '个人记录来源身份无效')
  return { server_id: serverId, trip_id: tripId }
}

function validateNextNotebook(next: Notebook, current: Notebook | null, identity: SnapshotIdentity): void {
  const expectedRevision = (current?.revision ?? 0) + 1
  if (
    next.server_id !== identity.server_id ||
    next.trip_id !== identity.trip_id ||
    next.revision !== expectedRevision ||
    (current && next.notebook_id !== current.notebook_id)
  ) throw new NotebookStoreError('invalid_notebook', '个人记录谱系或修订号无效')
  try { assertNotebookWire(createWire(next), identity) }
  catch (error) {
    if (error instanceof NotebookValidationError) throw new NotebookStoreError('invalid_notebook', error.message)
    throw error
  }
}

function createWire(notebook: Notebook) {
  const payload_json = JSON.stringify(notebook)
  return { schema_version: 1 as const, payload_json, payload_sha256: notebookPayloadSha256(payload_json) }
}

function notebookDirectory(root: string, identity: SnapshotIdentity | Notebook): string {
  return `${root}/${identity.server_id}/${identity.trip_id}`
}

function notebookPrefix(identity: SnapshotIdentity): string {
  return `${identity.server_id}/${identity.trip_id}/`
}

function snapshotKeyForNotebook(notebook: Notebook, payloadSha256: string): string {
  return `n${notebook.revision}-${payloadSha256}.json`
}

function notebookIdbKey(notebook: Notebook, hash: string): string {
  return `${notebook.server_id}/${notebook.trip_id}/${notebook.notebook_id}/n${notebook.revision}-${hash}`
}

function notebookIdbKeyParts(identity: SnapshotIdentity, notebookId: string, revision: number, hash: string): string {
  return `${identity.server_id}/${identity.trip_id}/${notebookId}/n${revision}-${hash}`
}

function receiptKeyFor(receipt: Receipt): string {
  return `r${receipt.revision}-${receipt.payload_sha256}.json`
}

function receiptIdbKey(receipt: Receipt): string {
  return `${receipt.server_id}/${receipt.trip_id}/${receipt.notebook_id}/r${receipt.revision}-${receipt.payload_sha256}`
}

function filenameRevision(key: string, prefix: 'n' | 'r'): number | null {
  const name = key.slice(key.lastIndexOf('/') + 1)
  const match = new RegExp(`^${prefix}([1-9]\\d*)-`).exec(name)
  if (!match) return null
  const revision = Number(match[1])
  return Number.isSafeInteger(revision) ? revision : null
}

function assertSameRevision(left: StoredNotebookRecord, right: StoredNotebookRecord): void {
  if (left.wire.payload_sha256 !== right.wire.payload_sha256 || left.wire.payload_json !== right.wire.payload_json) {
    throw new NotebookStoreError('notebook_conflict', '相同个人记录修订的内容不一致，原修订已保留')
  }
}

function sameReceipt(left: Receipt, right: Receipt): boolean {
  return left.schema_version === right.schema_version &&
    left.receipt_id === right.receipt_id &&
    left.server_id === right.server_id &&
    left.trip_id === right.trip_id &&
    left.notebook_id === right.notebook_id &&
    left.revision === right.revision &&
    left.payload_sha256 === right.payload_sha256 &&
    left.received_at === right.received_at &&
    left.status === right.status
}

async function fileExists(filesystem: FilesystemPlugin, path: string, directory: Directory): Promise<boolean> {
  try { await filesystem.stat({ path, directory }); return true }
  catch (error) {
    if (isNotFound(error)) return false
    throw storageUnavailable(error)
  }
}

function withNativeNotebookLock<T>(operation: () => Promise<T>): Promise<T> {
  const queued = nativeNotebookWriteQueue.then(operation)
  nativeNotebookWriteQueue = queued.then(() => undefined, () => undefined)
  return queued
}

function newStageId(): string {
  const bytes = new Uint8Array(12)
  globalThis.crypto.getRandomValues(bytes)
  return [...bytes].map(byte => byte.toString(16).padStart(2, '0')).join('')
}

async function cleanupStaging(filesystem: FilesystemPlugin, path: string, directory: Directory): Promise<void> {
  try { await filesystem.deleteFile({ path, directory }) }
  catch { /* Preserve the committed records and original failure. */ }
}

function conflict(message: string): NotebookStoreError {
  return new NotebookStoreError('notebook_conflict', message)
}

function writeFailed(_error: unknown): NotebookStoreError {
  return new NotebookStoreError('storage_write_failed', '本机未能保存个人记录；先前有效修订保持不变。')
}

function storageUnavailable(_error: unknown): NotebookStoreError {
  return new NotebookStoreError('storage_unavailable', '本机个人记录存储暂时无法访问。')
}

function isNotFound(error: unknown): boolean {
  if (!error || typeof error !== 'object') return false
  const value = error as { code?: unknown; message?: unknown }
  return value.code === 'OS-PLUG-FILE-0008' ||
    (typeof value.message === 'string' && /not found|does not exist|no such file/i.test(value.message))
}
