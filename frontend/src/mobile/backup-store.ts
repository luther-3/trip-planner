import { Directory, Encoding } from '@capacitor/filesystem'
import type { FilesystemPlugin } from '@capacitor/filesystem'
import { bytesToHex } from '@noble/hashes/utils.js'
import { sha256 } from '@noble/hashes/sha2.js'
import { mobilePlatform } from './platform'
import { base64ToBytes, bytesToBase64 } from './inbox-validation'
import { assertNoDuplicateJsonKeys } from './backup-validation'
import type {
  BackupRestorePermit,
  PersonalBackupImportReceipt,
  PersonalBackupStore,
  PendingPersonalBackupImport
} from './backup-types'

export const PERSONAL_BACKUP_DATABASE_NAME = 'trip-planner.mobile.backups.v1'
export const PERSONAL_BACKUP_FILESYSTEM_ROOT = 'trip-planner/mobile-backups/v1'
export const PERSONAL_BACKUP_EXPORT_CACHE_ROOT = 'trip-planner/mobile-backup-export/v1'

const DATABASE_VERSION = 1
const JOURNAL_DIRECTORY = 'journal'
const OWNER_DIRECTORY = 'owners'
const RECEIPT_DIRECTORY = 'receipts'
const STAGED_DIRECTORY = 'staged'
const MAX_BACKUP_BYTES = 64 * 1024 * 1024
const MAX_METADATA_BYTES = 2 * 1024 * 1024
const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/
const SHA256_PATTERN = /^[0-9a-f]{64}$/
const JOURNAL_FILE_PATTERN = /^j([0-9]{12})-([0-9a-f]{64})\.json$/
const OWNER_FILE_PATTERN = /^o([0-9]{12})-([0-9a-f]{64})\.json$/
const EXPORT_FILE_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\.json$/
const STAGED_FILE_PATTERN = /^([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})-([0-9a-f]{64})\.json$/

type JournalState = 'pending' | 'completed' | 'cancelled'

interface JournalEntryBody {
  schema_version: 1
  sequence: number
  previous_sha256: string | null
  skipped_sequences: number[]
  state: JournalState
  backup_id: string
  payload_sha256: string
  owner_sha256: string | null
  pending: PendingPersonalBackupImport | null
}

interface JournalEntry extends JournalEntryBody {
  record_sha256: string
}

interface OwnerEntryBody {
  schema_version: 1
  sequence: number
  previous_sha256: string | null
  skipped_sequences: number[]
  backup_id: string
  payload_sha256: string
  target_key: string
  /** Binds an uncommitted owner intent to the pending record that authorized it. */
  base_pending_sha256: string
}

interface OwnerEntry extends OwnerEntryBody {
  record_sha256: string
}

interface ReceiptFile extends PersonalBackupImportReceipt {
  storage_schema_version: 1
}

interface StagedPackage {
  storage_schema_version: 1
  file_name: string
  backup_id: string
  payload_sha256: string
  file_sha256: string
  file_size: number
  bytes: Blob | Uint8Array
}

interface LocatedRecord {
  sequence: number
  raw?: unknown
  fileName?: string
  load?: () => Promise<unknown>
}

interface JournalSnapshot {
  latest: JournalEntry | null
  history: JournalEntry[]
  maxSequence: number
  corruptSequences: number[]
  recoveryRequired: boolean
}

interface OwnerSnapshot {
  latest: OwnerEntry | null
  history: OwnerEntry[]
  maxSequence: number
  corruptSequences: number[]
  recoveryRequired: boolean
}

interface BackupDataAdapter {
  listJournal(): Promise<LocatedRecord[]>
  appendJournal(entry: JournalEntry): Promise<void>
  listOwners(): Promise<LocatedRecord[]>
  appendOwner(entry: OwnerEntry): Promise<void>
  readReceipt(backupId: string): Promise<unknown | null>
  addReceipt(receipt: ReceiptFile): Promise<void>
  readStage(fileName: string): Promise<StagedPackage | null>
  addStage(stage: StagedPackage): Promise<void>
  deleteStage(fileName: string): Promise<void>
}

export type BackupStoreErrorCode = 'backup_storage' | 'backup_conflict' | 'backup_pending' | 'backup_invalid' | 'backup_unsupported'

export class BackupStoreError extends Error {
  constructor(readonly code: BackupStoreErrorCode, message: string) {
    super(message)
    this.name = 'BackupStoreError'
  }
}

let backupWriteQueue: Promise<void> = Promise.resolve()
const journalReadCache = new WeakMap<BackupDataAdapter, { snapshot: JournalSnapshot; signature: string[] }>()
const ownerReadCache = new WeakMap<BackupDataAdapter, { snapshot: OwnerSnapshot; signature: string[] }>()

/** Create the platform-selected private M4 metadata and staging store. */
export function createPersonalBackupStore(): PersonalBackupStore {
  if (mobilePlatform.isNative()) return createFilesystemBackupStore(mobilePlatform.filesystem)
  return createIndexedDbBackupStore()
}

/** Filesystem implementation; data lives under Directory.Data and only the temporary export lives in Cache. */
export function createFilesystemBackupStore(
  filesystem: FilesystemPlugin,
  options: { dataRoot?: string; cacheRoot?: string } = {}
): PersonalBackupStore {
  const dataRoot = options.dataRoot ?? PERSONAL_BACKUP_FILESYSTEM_ROOT
  const cacheRoot = options.cacheRoot ?? PERSONAL_BACKUP_EXPORT_CACHE_ROOT

  async function ensureDirectory(path: string, directory: Directory): Promise<void> {
    try {
      const current = await filesystem.stat({ path, directory })
      if (current.type !== 'directory') throw storageError()
    } catch (error) {
      if (!isNotFound(error)) throw storageError()
      try { await filesystem.mkdir({ path, directory, recursive: true }) }
      catch (mkdirError) {
        // A concurrent creator is harmless only when the resulting path is a directory.
        try {
          const current = await filesystem.stat({ path, directory })
          if (current.type === 'directory') return
        } catch { /* Preserve the stable storage failure below. */ }
        throw storageError(mkdirError)
      }
    }
  }

  async function tryStat(path: string, directory: Directory): Promise<Awaited<ReturnType<FilesystemPlugin['stat']>> | null> {
    try { return await filesystem.stat({ path, directory }) }
    catch (error) {
      if (isNotFound(error)) return null
      throw storageError(error)
    }
  }

  async function readText(path: string, directory: Directory, maxBytes = MAX_METADATA_BYTES): Promise<string | null> {
    const stat = await tryStat(path, directory)
    if (!stat) return null
    if (stat.type !== 'file' || !Number.isSafeInteger(stat.size) || stat.size < 0 || stat.size > maxBytes) throw invalidStoreData()
    try {
      const result = await filesystem.readFile({ path, directory, encoding: Encoding.UTF8 })
      if (typeof result.data !== 'string') throw invalidStoreData()
      return result.data
    } catch (error) {
      if (error instanceof BackupStoreError) throw error
      throw storageError(error)
    }
  }

  async function readBytes(path: string, directory: Directory, expectedSize?: number): Promise<Uint8Array | null> {
    const stat = await tryStat(path, directory)
    if (!stat) return null
    if (stat.type !== 'file' || !Number.isSafeInteger(stat.size) || stat.size < 1 || stat.size > MAX_BACKUP_BYTES ||
        (expectedSize !== undefined && stat.size !== expectedSize)) throw invalidStoreData()
    try {
      const result = await filesystem.readFile({ path, directory })
      if (typeof result.data !== 'string') throw invalidStoreData()
      const bytes = base64ToBytes(result.data)
      if (bytes.byteLength !== stat.size) throw invalidStoreData()
      return bytes
    } catch (error) {
      if (error instanceof BackupStoreError) throw error
      throw storageError(error)
    }
  }

  async function writeTextNew(path: string, directory: Directory, value: string): Promise<void> {
    const existing = await readText(path, directory)
    if (existing !== null) {
      if (existing === value) return
      throw conflictError()
    }
    const parent = parentPath(path)
    await ensureDirectory(parent, directory)
    const stagePath = `${parent}/.${fileName(path)}.tmp-${newStageId()}`
    try {
      await filesystem.writeFile({ path: stagePath, directory, data: value, encoding: Encoding.UTF8, recursive: true })
      if (await readText(stagePath, directory) !== value) throw storageError()
      if (await tryStat(path, directory)) {
        const raced = await readText(path, directory)
        if (raced === value) { await deleteFileQuietly(stagePath, directory); return }
        throw conflictError()
      }
      try { await filesystem.rename({ from: stagePath, to: path, directory, toDirectory: directory }) }
      catch (error) {
        const raced = await readText(path, directory)
        if (raced === value) { await deleteFileQuietly(stagePath, directory); return }
        throw error
      }
      if (await readText(path, directory) !== value) throw storageError()
    } catch (error) {
      await deleteFileQuietly(stagePath, directory)
      if (error instanceof BackupStoreError) throw error
      throw storageError(error)
    }
  }

  async function writeBytesNew(path: string, directory: Directory, bytes: Uint8Array, expectedSha256: string): Promise<void> {
    const existing = await readBytes(path, directory, bytes.byteLength)
    if (existing) {
      const same = sha256Hex(existing) === expectedSha256 && bytesEqual(existing, bytes)
      existing.fill(0)
      if (same) return
      throw conflictError()
    }
    const parent = parentPath(path)
    await ensureDirectory(parent, directory)
    const stagePath = `${parent}/.${fileName(path)}.tmp-${newStageId()}`
    let finalCreated = false
    try {
      await filesystem.writeFile({ path: stagePath, directory, data: bytesToBase64(bytes), recursive: true })
      const staged = await readBytes(stagePath, directory, bytes.byteLength)
      if (!staged || sha256Hex(staged) !== expectedSha256 || !bytesEqual(staged, bytes)) throw storageError()
      staged.fill(0)
      if (await tryStat(path, directory)) {
        const raced = await readBytes(path, directory, bytes.byteLength)
        const same = !!raced && sha256Hex(raced) === expectedSha256 && bytesEqual(raced, bytes)
        raced?.fill(0)
        if (same) { await deleteFileQuietly(stagePath, directory); return }
        throw conflictError()
      }
      try { await filesystem.rename({ from: stagePath, to: path, directory, toDirectory: directory }) }
      catch (error) {
        const raced = await readBytes(path, directory, bytes.byteLength)
        const same = !!raced && sha256Hex(raced) === expectedSha256 && bytesEqual(raced, bytes)
        raced?.fill(0)
        if (same) { await deleteFileQuietly(stagePath, directory); return }
        throw error
      }
      finalCreated = true
      const committed = await readBytes(path, directory, bytes.byteLength)
      const same = !!committed && sha256Hex(committed) === expectedSha256 && bytesEqual(committed, bytes)
      committed?.fill(0)
      if (!same) throw storageError()
    } catch (error) {
      await deleteFileQuietly(stagePath, directory)
      if (finalCreated) await deleteFileQuietly(path, directory)
      if (error instanceof BackupStoreError) throw error
      throw storageError(error)
    }
  }

  /** Replace only the exact UUID+file-SHA stage after its sidecar owner was verified. */
  async function writeBytesReplaceOwned(path: string, directory: Directory, bytes: Uint8Array, expectedSha256: string, owner: StagedPackage): Promise<void> {
    const parent = parentPath(path)
    await ensureDirectory(parent, directory)
    const stagePath = `${parent}/.${fileName(path)}.repair-${newStageId()}`
    try {
      await filesystem.writeFile({ path: stagePath, directory, data: bytesToBase64(bytes), recursive: true })
      const staged = await readBytes(stagePath, directory, bytes.byteLength)
      const stagedMatches = !!staged && sha256Hex(staged) === expectedSha256 && bytesEqual(staged, bytes)
      staged?.fill(0)
      if (!stagedMatches) throw storageError()

      const metadataPath = `${path}.meta.json`
      const latestMetadata = await readText(metadataPath, directory)
      assertStageMetadataOwner(latestMetadata, owner)
      const current = await tryStat(path, directory)
      if (current && current.type !== 'file') throw invalidStoreData()
      if (current) await deleteFileQuietly(path, directory)
      try { await filesystem.rename({ from: stagePath, to: path, directory, toDirectory: directory }) }
      catch (error) {
        const raced = await readBytes(path, directory, bytes.byteLength)
        const same = !!raced && sha256Hex(raced) === expectedSha256 && bytesEqual(raced, bytes)
        raced?.fill(0)
        if (!same) throw error
        await deleteFileQuietly(stagePath, directory)
      }
      const committed = await readBytes(path, directory, bytes.byteLength)
      const committedMatches = !!committed && sha256Hex(committed) === expectedSha256 && bytesEqual(committed, bytes)
      committed?.fill(0)
      if (!committedMatches) throw storageError()
    } catch (error) {
      await deleteFileQuietly(stagePath, directory)
      if (error instanceof BackupStoreError) throw error
      throw storageError(error)
    }
  }

  /** Rewrite only malformed or same-owner sidecar metadata in the private stage root. */
  async function writeTextReplaceOwned(path: string, directory: Directory, value: string, owner: StagedPackage): Promise<void> {
    const parent = parentPath(path)
    await ensureDirectory(parent, directory)
    const stagePath = `${parent}/.${fileName(path)}.repair-${newStageId()}`
    try {
      await filesystem.writeFile({ path: stagePath, directory, data: value, encoding: Encoding.UTF8, recursive: true })
      if (await readText(stagePath, directory) !== value) throw storageError()
      const latestMetadata = await readText(path, directory)
      assertStageMetadataOwner(latestMetadata, owner)
      const current = await tryStat(path, directory)
      if (current && current.type !== 'file') throw invalidStoreData()
      if (current) await deleteFileQuietly(path, directory)
      try { await filesystem.rename({ from: stagePath, to: path, directory, toDirectory: directory }) }
      catch (error) {
        if (await readText(path, directory) !== value) throw error
        await deleteFileQuietly(stagePath, directory)
      }
      if (await readText(path, directory) !== value) throw storageError()
    } catch (error) {
      await deleteFileQuietly(stagePath, directory)
      if (error instanceof BackupStoreError) throw error
      throw storageError(error)
    }
  }

  async function listDirectory(path: string, directory: Directory): Promise<Array<{ name: string; type: string }>> {
    try { return (await filesystem.readdir({ path, directory })).files }
    catch (error) {
      if (isNotFound(error)) return []
      throw storageError(error)
    }
  }

  const adapter: BackupDataAdapter = {
    async listJournal() {
      const folder = `${dataRoot}/${JOURNAL_DIRECTORY}`
      const files = await listDirectory(folder, Directory.Data)
      const located: LocatedRecord[] = []
      for (const file of files) {
        if (file.name.startsWith('.')) continue
        const match = JOURNAL_FILE_PATTERN.exec(file.name)
        if (!match || file.type !== 'file') throw invalidStoreData()
        const sequence = Number(match[1])
        located.push({ sequence, fileName: file.name, load: () => readText(`${folder}/${file.name}`, Directory.Data) })
      }
      return located
    },
    async appendJournal(entry) {
      const name = journalFileName(entry)
      await writeTextNew(`${dataRoot}/${JOURNAL_DIRECTORY}/${name}`, Directory.Data, JSON.stringify(entry))
    },
    async listOwners() {
      const folder = `${dataRoot}/${OWNER_DIRECTORY}`
      const files = await listDirectory(folder, Directory.Data)
      const located: LocatedRecord[] = []
      for (const file of files) {
        if (file.name.startsWith('.')) continue
        const match = OWNER_FILE_PATTERN.exec(file.name)
        if (!match || file.type !== 'file') throw invalidStoreData()
        located.push({ sequence: Number(match[1]), fileName: file.name, load: () => readText(`${folder}/${file.name}`, Directory.Data) })
      }
      return located
    },
    async appendOwner(entry) {
      const name = ownerFileName(entry)
      await writeTextNew(`${dataRoot}/${OWNER_DIRECTORY}/${name}`, Directory.Data, JSON.stringify(entry))
    },
    async readReceipt(backupId) {
      return await readText(`${dataRoot}/${RECEIPT_DIRECTORY}/${backupId}.json`, Directory.Data)
    },
    async addReceipt(receipt) {
      await writeTextNew(`${dataRoot}/${RECEIPT_DIRECTORY}/${receipt.backup_id}.json`, Directory.Data, JSON.stringify(receipt))
    },
    async readStage(fileName) {
      const path = `${dataRoot}/${STAGED_DIRECTORY}/${fileName}`
      const metadataText = await readText(`${path}.meta.json`, Directory.Data)
      if (metadataText === null) return null
      let metadata: unknown
      try { metadata = JSON.parse(metadataText) as unknown }
      catch { throw invalidStoreData() }
      const bytes = await readBytes(path, Directory.Data)
      if (!bytes) throw invalidStoreData()
      return { ...(metadata as object), bytes } as StagedPackage
    },
    async addStage(stage) {
      const path = `${dataRoot}/${STAGED_DIRECTORY}/${stage.file_name}`
      const proposedBytes = await stageBytes(stage)
      const { bytes: _bytes, ...metadata } = stage
      const metadataPath = `${path}.meta.json`
      try {
        const existingMetadata = await readText(metadataPath, Directory.Data)
        assertStageMetadataOwner(existingMetadata, stage)
        const stat = await tryStat(path, Directory.Data)
        if (stat && stat.type !== 'file') throw invalidStoreData()
        let bytesMatch = false
        if (stat && stat.size === stage.file_size) {
          try {
            const existing = await readBytes(path, Directory.Data)
            if (existing) {
              bytesMatch = existing.byteLength === stage.file_size && sha256Hex(existing) === stage.file_sha256 && bytesEqual(existing, proposedBytes)
              existing.fill(0)
            }
          } catch (error) {
            if (!(error instanceof BackupStoreError && error.code === 'backup_invalid')) throw error
          }
        }
        if (!bytesMatch) await writeBytesReplaceOwned(path, Directory.Data, proposedBytes, stage.file_sha256, stage)
        const expectedMetadata = JSON.stringify(metadata)
        if (existingMetadata !== expectedMetadata) await writeTextReplaceOwned(metadataPath, Directory.Data, expectedMetadata, stage)
      } finally { proposedBytes.fill(0) }
    },
    async deleteStage(fileName) {
      const path = `${dataRoot}/${STAGED_DIRECTORY}/${fileName}`
      await deleteFileQuietly(path, Directory.Data)
      await deleteFileQuietly(`${path}.meta.json`, Directory.Data)
    }
  }

  return createBackupStoreWithAdapter(adapter, {
    async writeExportCache(fileName, bytes, expectedSha256) {
      requireExportFileName(fileName)
      requireSha256(expectedSha256)
      if (bytes.byteLength < 1 || bytes.byteLength > MAX_BACKUP_BYTES || sha256Hex(bytes) !== expectedSha256) throw invalidStoreData()
      await writeBytesNew(`${cacheRoot}/${fileName}`, Directory.Cache, bytes, expectedSha256)
      const readBack = await readBytes(`${cacheRoot}/${fileName}`, Directory.Cache, bytes.byteLength)
      if (!readBack || sha256Hex(readBack) !== expectedSha256 || !bytesEqual(readBack, bytes)) {
        readBack?.fill(0)
        await deleteFileQuietly(`${cacheRoot}/${fileName}`, Directory.Cache)
        throw storageError()
      }
      return readBack
    },
    async readExportCache(fileName, expectedByteSize, expectedSha256) {
      requireExportFileName(fileName)
      requireExpectedFile(expectedByteSize, expectedSha256)
      const bytes = await readBytes(`${cacheRoot}/${fileName}`, Directory.Cache, expectedByteSize)
      if (!bytes || sha256Hex(bytes) !== expectedSha256) { bytes?.fill(0); throw invalidStoreData() }
      return bytes
    },
    async cleanupExport(fileName) {
      requireExportFileName(fileName)
      await deleteFileQuietly(`${cacheRoot}/${fileName}`, Directory.Cache)
    }
  })

  async function deleteFileQuietly(path: string, directory: Directory): Promise<void> {
    try { await filesystem.deleteFile({ path, directory }) }
    catch (error) { if (!isNotFound(error)) throw storageError(error) }
  }
}

/** Browser implementation uses a dedicated IndexedDB database and stores Blobs, not backup text in preferences/localStorage. */
export function createIndexedDbBackupStore(options: { databaseName?: string } = {}): PersonalBackupStore {
  const databaseName = options.databaseName ?? PERSONAL_BACKUP_DATABASE_NAME
  let databasePromise: Promise<IDBDatabase> | null = null

  function openDatabase(): Promise<IDBDatabase> {
    if (databasePromise) return databasePromise
    databasePromise = new Promise<IDBDatabase>((resolve, reject) => {
      let request: IDBOpenDBRequest
      try { request = indexedDB.open(databaseName, DATABASE_VERSION) }
      catch (error) { databasePromise = null; reject(storageError(error)); return }
      request.onupgradeneeded = () => {
        const database = request.result
        if (!database.objectStoreNames.contains('journal')) database.createObjectStore('journal', { keyPath: 'sequence' })
        if (!database.objectStoreNames.contains('owners')) database.createObjectStore('owners', { keyPath: 'sequence' })
        if (!database.objectStoreNames.contains('receipts')) database.createObjectStore('receipts', { keyPath: 'backup_id' })
        if (!database.objectStoreNames.contains('staged')) database.createObjectStore('staged', { keyPath: 'file_name' })
      }
      request.onsuccess = () => {
        const database = request.result
        database.onversionchange = () => { database.close(); databasePromise = null }
        resolve(database)
      }
      request.onerror = () => { databasePromise = null; reject(storageError(request.error)) }
      request.onblocked = () => { databasePromise = null; reject(storageError()) }
    })
    return databasePromise
  }

  async function listStore(storeName: string): Promise<LocatedRecord[]> {
    const database = await openDatabase()
    return await new Promise((resolve, reject) => {
      let transaction: IDBTransaction
      try { transaction = database.transaction(storeName, 'readonly') }
      catch (error) { reject(storageError(error)); return }
      const records: LocatedRecord[] = []
      const request = transaction.objectStore(storeName).openCursor()
      request.onsuccess = () => {
        const cursor = request.result
        if (!cursor) return
        if (!Number.isSafeInteger(cursor.key) || Number(cursor.key) < 1) {
          try { transaction.abort() } catch { /* Already closing. */ }
          reject(invalidStoreData())
          return
        }
        records.push({ sequence: Number(cursor.key), raw: cursor.value })
        cursor.continue()
      }
      request.onerror = () => reject(storageError(request.error))
      transaction.onerror = () => reject(storageError(transaction.error))
      transaction.onabort = () => reject(storageError(transaction.error))
      transaction.oncomplete = () => resolve(records)
    })
  }

  async function addStoreRecord(storeName: string, record: JournalEntry | OwnerEntry | ReceiptFile | StagedPackage): Promise<void> {
    const database = await openDatabase()
    await new Promise<void>((resolve, reject) => {
      let transaction: IDBTransaction
      try { transaction = database.transaction(storeName, 'readwrite') }
      catch (error) { reject(storageError(error)); return }
      try { transaction.objectStore(storeName).add(record) }
      catch (error) { reject(storageError(error)); return }
      transaction.oncomplete = () => resolve()
      transaction.onerror = () => reject(isConstraint(transaction.error) ? conflictError() : storageError(transaction.error))
      transaction.onabort = () => reject(isConstraint(transaction.error) ? conflictError() : storageError(transaction.error))
    })
  }

  async function getStoreRecord(storeName: string, key: IDBValidKey): Promise<unknown | null> {
    const database = await openDatabase()
    return await new Promise((resolve, reject) => {
      let transaction: IDBTransaction
      try { transaction = database.transaction(storeName, 'readonly') }
      catch (error) { reject(storageError(error)); return }
      const request = transaction.objectStore(storeName).get(key)
      request.onsuccess = () => resolve(request.result === undefined ? null : request.result)
      request.onerror = () => reject(storageError(request.error))
      transaction.onerror = () => reject(storageError(transaction.error))
      transaction.onabort = () => reject(storageError(transaction.error))
    })
  }

  async function deleteStoreRecord(storeName: string, key: IDBValidKey): Promise<void> {
    const database = await openDatabase()
    await new Promise<void>((resolve, reject) => {
      let transaction: IDBTransaction
      try { transaction = database.transaction(storeName, 'readwrite') }
      catch (error) { reject(storageError(error)); return }
      transaction.objectStore(storeName).delete(key)
      transaction.oncomplete = () => resolve()
      transaction.onerror = () => reject(storageError(transaction.error))
      transaction.onabort = () => reject(storageError(transaction.error))
    })
  }

  async function putOwnedStage(stage: StagedPackage): Promise<void> {
    const database = await openDatabase()
    await new Promise<void>((resolve, reject) => {
      let transaction: IDBTransaction
      try { transaction = database.transaction('staged', 'readwrite') }
      catch (error) { reject(storageError(error)); return }
      const store = transaction.objectStore('staged')
      const request = store.get(stage.file_name)
      let failure: BackupStoreError | null = null
      request.onsuccess = () => {
        const existing = request.result
        if (existing === undefined) {
          try { store.add(stage) }
          catch (error) { failure = storageError(error); try { transaction.abort() } catch { /* closing */ } }
          return
        }
        try {
          // Only repair the exact M4 stage whose metadata binds the same UUID,
          // payload digest and whole-file digest. Other metadata stays untouched.
          assertStagedRecordOwner(existing, stage)
          store.put(stage)
        } catch (error) {
          failure = error instanceof BackupStoreError ? error : storageError(error)
          try { transaction.abort() } catch { /* closing */ }
        }
      }
      request.onerror = () => { failure = storageError(request.error); try { transaction.abort() } catch { /* closing */ } }
      transaction.oncomplete = () => resolve()
      transaction.onerror = () => reject(failure || (isConstraint(transaction.error) ? conflictError() : storageError(transaction.error)))
      transaction.onabort = () => reject(failure || (isConstraint(transaction.error) ? conflictError() : storageError(transaction.error)))
    })
  }

  const adapter: BackupDataAdapter = {
    listJournal: () => listStore('journal'),
    appendJournal: entry => addStoreRecord('journal', entry),
    listOwners: () => listStore('owners'),
    appendOwner: entry => addStoreRecord('owners', entry),
    readReceipt: backupId => getStoreRecord('receipts', backupId),
    addReceipt: receipt => addStoreRecord('receipts', receipt),
    async readStage(fileName) {
      const input = await getStoreRecord('staged', fileName)
      if (input === null) return null
      const record = validateStagedRecord(input)
      return record
    },
    async addStage(stage) {
      const proposedBytes = await stageBytes(stage)
      try {
        const existing = await getStoreRecord('staged', stage.file_name)
        if (existing !== null) {
          assertStagedRecordOwner(existing, stage)
          try {
            const checked = validateStagedRecord(existing)
            const bytes = await stageBytes(checked)
            const same = bytes.byteLength === stage.file_size && sha256Hex(bytes) === stage.file_sha256 && bytesEqual(bytes, proposedBytes)
            bytes.fill(0)
            if (same) return
          } catch (error) {
            if (!(error instanceof BackupStoreError && error.code === 'backup_invalid')) throw error
            // The row metadata still proves ownership; replace only its damaged byte payload.
          }
        }
        await putOwnedStage(stage)
      } finally { proposedBytes.fill(0) }
    },
    deleteStage: fileName => deleteStoreRecord('staged', fileName)
  }

  const cache = {
    async writeExportCache(_fileName: string, _bytes: Uint8Array, _expectedSha256: string): Promise<Uint8Array> {
      throw storageError()
    },
    async readExportCache(_fileName: string, _expectedByteSize: number, _expectedSha256: string): Promise<Uint8Array> {
      throw storageError()
    },
    async cleanupExport(_fileName: string): Promise<void> { /* Browser exports are Blob downloads, not private Cache files. */ }
  }
  return createBackupStoreWithAdapter(adapter, cache)
}

/** The shared state machine contains only M4 journal/stage/receipt metadata, never domain records. */
function createBackupStoreWithAdapter(
  adapter: BackupDataAdapter,
  cache: Pick<PersonalBackupStore, 'writeExportCache' | 'readExportCache' | 'cleanupExport'>
): PersonalBackupStore {
  return {
    writeExportCache: cache.writeExportCache,
    readExportCache: cache.readExportCache,
    cleanupExport: cache.cleanupExport,

    async stageImport(input) {
      return withWriteQueue(async () => {
        const fileName = stagedFileName(input.backup_id, input.file_sha256)
        validateStageInput(input, fileName)
        const proposed: StagedPackage = {
          storage_schema_version: 1,
          file_name: fileName,
          backup_id: input.backup_id,
          payload_sha256: input.payload_sha256,
          file_sha256: input.file_sha256,
          file_size: input.file_size,
          bytes: new Blob([input.bytes.slice().buffer as ArrayBuffer], { type: 'application/json' })
        }
        await adapter.addStage(proposed)
        const readBack = await adapter.readStage(fileName)
        if (!readBack || !sameStagedPackage(readBack, proposed)) throw storageError()
        const readBackBytes = await stageBytes(readBack)
        const valid = readBackBytes.byteLength === input.file_size && sha256Hex(readBackBytes) === input.file_sha256 && bytesEqual(readBackBytes, input.bytes)
        readBackBytes.fill(0)
        if (!valid) throw storageError()
      })
    },

    async readStagedImport(input) {
      requireStagedFileName(input.file_name)
      requireExpectedFile(input.file_size, input.file_sha256)
      const record = await adapter.readStage(input.file_name)
      if (!record || record.file_sha256 !== input.file_sha256 || record.file_size !== input.file_size) throw storageError()
      const bytes = await stageBytes(record)
      if (sha256Hex(bytes) !== input.file_sha256) { bytes.fill(0); throw invalidStoreData() }
      return bytes
    },

    async cleanupStagedImport(fileName) {
      return withWriteQueue(async () => {
        requireStagedFileName(fileName)
        await adapter.deleteStage(fileName)
      })
    },

    async readPending() {
      const journal = await readJournal(adapter)
      const owners = await readOwners(adapter)
      let recoveryRequired = journal.recoveryRequired || owners.recoveryRequired
      const latest = journal.latest
      const pending = latest?.state === 'pending' ? latest.pending : null
      if (pending && pending.current_target) {
        if (!ownerMatchesCurrent(pending, latest, owners.latest)) recoveryRequired = true
      } else if (pending && latest && latest.owner_sha256 !== null) {
        recoveryRequired = true
      } else if (pending && latest && owners.latest && owners.latest.backup_id === pending.backup_id &&
                 owners.latest.payload_sha256 === pending.payload_sha256 && owners.latest.base_pending_sha256 === latest.record_sha256) {
        // A durable owner intent written just before a crash but not yet bound
        // into the pending journal must be reconciled by reselecting that target.
        recoveryRequired = true
      }
      if (!latest && owners.latest) recoveryRequired = true
      const rebuildInitialAllowed = canRebuildInitialJournal(journal, owners)
      return { pending, recovery_required: recoveryRequired, rebuild_initial_allowed: rebuildInitialAllowed }
    },

    async beginPending(pendingInput) {
      return withWriteQueue(async () => {
        const pending = assertPending(pendingInput)
        const staged = await adapter.readStage(pending.staged_file_name)
        if (!staged || !samePendingStage(staged, pending)) throw storageError()
        const receipt = await adapter.readReceipt(pending.backup_id)
        if (receipt !== null) {
          const stored = assertReceiptRecord(receipt)
          if (stored.payload_sha256 !== pending.payload_sha256) throw conflictError()
          throw conflictError()
        }
        const journal = await readJournal(adapter)
        if (journal.latest?.state === 'pending' && journal.latest.pending) {
          if (samePendingIdentity(journal.latest.pending, pending)) return clonePending(journal.latest.pending)
          throw pendingError()
        }
        const owners = await readOwners(adapter)
        // A valid owner history with no journal is not an empty first-start
        // state: it may be the only remaining evidence of an authorized
        // target write. Never let a fresh begin erase that safety boundary.
        if (owners.recoveryRequired || (!journal.latest && owners.history.length > 0) ||
            (journal.recoveryRequired && !canRebuildInitialJournal(journal, owners))) throw pendingError()
        if (pending.phase !== 'staged' || pending.current_target !== null || !allIndexesZero(pending)) throw invalidStoreData()
        const entry = makeJournalEntry(journal, {
          state: 'pending',
          backup_id: pending.backup_id,
          payload_sha256: pending.payload_sha256,
          owner_sha256: null,
          pending
        })
        await adapter.appendJournal(entry)
        const confirmed = await readJournal(adapter)
        if (!confirmed.latest || confirmed.latest.record_sha256 !== entry.record_sha256 || confirmed.latest.state !== 'pending') throw storageError()
        return clonePending(confirmed.latest.pending!)
      })
    },

    async appendPending(pendingInput) {
      return withWriteQueue(async () => {
        const next = assertPending(pendingInput)
        const journal = await readJournal(adapter)
        const previous = journal.latest?.state === 'pending' ? journal.latest.pending : null
        if (!previous || !samePendingIdentity(previous, next)) throw pendingError()
        validatePendingTransition(previous, next, false)
        const ownerSha = next.current_target ? journal.latest?.owner_sha256 ?? null : null
        if (next.current_target && !ownerMatchesCurrent(next, journal.latest, (await readOwners(adapter)).latest)) throw pendingError()
        const entry = makeJournalEntry(journal, {
          state: 'pending', backup_id: next.backup_id, payload_sha256: next.payload_sha256,
          owner_sha256: ownerSha, pending: next
        })
        await adapter.appendJournal(entry)
        const confirmed = await readJournal(adapter)
        if (!confirmed.latest || confirmed.latest.record_sha256 !== entry.record_sha256 || confirmed.recoveryRequired) throw storageError()
        return clonePending(confirmed.latest.pending!)
      })
    },

    async readReceipt(backupId) {
      requireUuid(backupId)
      const value = await adapter.readReceipt(backupId)
      if (value === null) return null
      const record = assertReceiptRecord(value)
      if (record.backup_id !== backupId) throw invalidStoreData()
      return receiptValue(record)
    },

    async completeImport(receiptInput) {
      return withWriteQueue(async () => {
        const receipt = assertReceipt(receiptInput)
        // A same-ID/different-hash receipt is a direct identity conflict even
        // when some other journal record is pending; inspect it before any write.
        const oldReceiptValue = await adapter.readReceipt(receipt.backup_id)
        let storedReceipt: ReceiptFile | null = null
        if (oldReceiptValue !== null) {
          storedReceipt = assertReceiptRecord(oldReceiptValue)
          if (storedReceipt.payload_sha256 !== receipt.payload_sha256) throw conflictError()
        }
        const journal = await readJournal(adapter)
        const owners = await readOwners(adapter)
        let stageName: string | null = null
        const active = journal.latest?.state === 'pending' ? journal.latest.pending : null
        let needsCompletionRecord = false
        if (active) {
          if (active.backup_id !== receipt.backup_id || active.payload_sha256 !== receipt.payload_sha256) {
            throw pendingError()
          }
          if (active.phase !== 'verify' || active.current_target !== null || !journal.latest || journal.latest.owner_sha256 !== null ||
              journal.recoveryRequired || owners.recoveryRequired) {
            throw pendingError()
          }
          const ownerAhead = !!owners.latest && owners.latest.backup_id === active.backup_id &&
            owners.latest.payload_sha256 === active.payload_sha256 && owners.latest.base_pending_sha256 === journal.latest?.record_sha256
          if (ownerAhead) throw pendingError()
          stageName = active.staged_file_name
          needsCompletionRecord = true
        } else {
          const completed = findLast(journal.history, entry => entry.state === 'completed' && entry.backup_id === receipt.backup_id && entry.payload_sha256 === receipt.payload_sha256)
          if (completed) {
            stageName = findLast(journal.history, entry => entry.state === 'pending' && entry.backup_id === receipt.backup_id && entry.payload_sha256 === receipt.payload_sha256)?.pending?.staged_file_name ?? null
          } else throw pendingError()
        }

        // Validate the active package and verify phase before creating any
        // success receipt. A call for a different pending package must leave
        // the receipt store byte-for-byte untouched.
        if (oldReceiptValue === null && !needsCompletionRecord) {
          // A terminal completion without its immutable receipt is corruption,
          // not permission to manufacture a new success claim.
          throw invalidStoreData()
        }

        if (!storedReceipt) {
          const proposed: ReceiptFile = { storage_schema_version: 1, ...receipt }
          try { await adapter.addReceipt(proposed) }
          catch (error) {
            if (!(error instanceof BackupStoreError && error.code === 'backup_conflict')) throw error
            const raced = await adapter.readReceipt(receipt.backup_id)
            if (raced === null) throw storageError()
            storedReceipt = assertReceiptRecord(raced)
            if (storedReceipt.payload_sha256 !== receipt.payload_sha256) throw conflictError()
          }
        }
        const verifiedReceipt = assertReceiptRecord(await adapter.readReceipt(receipt.backup_id))
        if (verifiedReceipt.payload_sha256 !== receipt.payload_sha256) throw storageError()

        if (needsCompletionRecord) {
          const entry = makeJournalEntry(journal, {
            state: 'completed', backup_id: receipt.backup_id,
            payload_sha256: receipt.payload_sha256, owner_sha256: null, pending: null
          })
          await adapter.appendJournal(entry)
          const confirmed = await readJournal(adapter)
          if (!confirmed.latest || confirmed.latest.record_sha256 !== entry.record_sha256 || confirmed.latest.state !== 'completed') throw storageError()
        }
        // Receipt and terminal journal are durable before the large private stage is removed.
        if (stageName) {
          try { await adapter.deleteStage(stageName) }
          catch { /* A valid receipt and terminal record remain authoritative; only this owned private copy may remain. */ }
        }
      })
    },

    async createPermit(input) {
      return withWriteQueue(async () => {
        requireUuid(input.backup_id)
        requireSha256(input.payload_sha256)
        requireTargetKey(input.target_key)
        let journal = await readJournal(adapter)
        let pending = journal.latest?.state === 'pending' ? journal.latest.pending : null
        if (!pending || pending.backup_id !== input.backup_id || pending.payload_sha256 !== input.payload_sha256) throw pendingError()
        if (pending.current_target !== null && pending.current_target !== input.target_key) throw pendingError()
        let owners = await readOwners(adapter)
        let owner = owners.latest

        if (pending.current_target === input.target_key && !journal.recoveryRequired && !owners.recoveryRequired &&
            ownerMatchesCurrent(pending, journal.latest, owner)) {
          return makePermit(input, adapter)
        }

        let ownerDigest: string
        const ownerIntentAhead = !!owner && owner.backup_id === pending.backup_id &&
          owner.payload_sha256 === pending.payload_sha256 && owner.base_pending_sha256 === journal.latest?.record_sha256
        if (ownerIntentAhead && owner!.target_key !== input.target_key) throw pendingError()
        if (ownerIntentAhead && owner!.target_key === input.target_key && !owners.recoveryRequired) {
          ownerDigest = owner!.record_sha256
        } else {
          const newOwner = makeOwnerEntry(owners, {
            backup_id: pending.backup_id,
            payload_sha256: pending.payload_sha256,
            target_key: input.target_key,
            base_pending_sha256: journal.latest!.record_sha256
          })
          await adapter.appendOwner(newOwner)
          owners = await readOwners(adapter)
          owner = owners.latest
          if (!owner || owner.record_sha256 !== newOwner.record_sha256 || owners.recoveryRequired) throw storageError()
          ownerDigest = owner.record_sha256
        }

        const next = { ...pending, current_target: input.target_key, updated_at: new Date().toISOString() }
        validatePendingTransition(pending, next, true)
        journal = await readJournal(adapter)
        const entry = makeJournalEntry(journal, {
          state: 'pending', backup_id: next.backup_id, payload_sha256: next.payload_sha256,
          owner_sha256: ownerDigest, pending: next
        })
        await adapter.appendJournal(entry)
        const confirmed = await readJournal(adapter)
        owners = await readOwners(adapter)
        if (!confirmed.latest || confirmed.latest.record_sha256 !== entry.record_sha256 || confirmed.recoveryRequired ||
            !ownerMatchesCurrent(confirmed.latest.pending!, confirmed.latest, owners.latest)) throw storageError()
        return makePermit(input, adapter)
      })
    },

    async clearCurrentTarget(pendingInput) {
      return withWriteQueue(async () => {
        const next = assertPending(pendingInput)
        if (next.current_target !== null) throw invalidStoreData()
        const journal = await readJournal(adapter)
        const previous = journal.latest?.state === 'pending' ? journal.latest.pending : null
        if (!previous || !samePendingIdentity(previous, next)) throw pendingError()
        validatePendingTransition(previous, next, true)
        if (previous.current_target === null) {
          if (samePending(previous, next)) return clonePending(previous)
          throw invalidStoreData()
        }
        const entry = makeJournalEntry(journal, {
          state: 'pending', backup_id: next.backup_id, payload_sha256: next.payload_sha256,
          owner_sha256: null, pending: next
        })
        await adapter.appendJournal(entry)
        const confirmed = await readJournal(adapter)
        if (!confirmed.latest || confirmed.latest.record_sha256 !== entry.record_sha256 || confirmed.recoveryRequired) throw storageError()
        return clonePending(confirmed.latest.pending!)
      })
    },

    async cancelPending(input) {
      return withWriteQueue(async () => {
        requireUuid(input.backup_id)
        requireSha256(input.payload_sha256)
        const journal = await readJournal(adapter)
        const pending = journal.latest?.state === 'pending' ? journal.latest.pending : null
        if (!pending || pending.backup_id !== input.backup_id || pending.payload_sha256 !== input.payload_sha256) throw pendingError()
        const owners = await readOwners(adapter)
        const ownerAhead = !!owners.latest && owners.latest.backup_id === pending.backup_id &&
          owners.latest.payload_sha256 === pending.payload_sha256 && owners.latest.base_pending_sha256 === journal.latest?.record_sha256
        if (pending.phase !== 'staged' || pending.current_target !== null || !allIndexesZero(pending) || journal.recoveryRequired || ownerAhead) throw pendingError()
        const entry = makeJournalEntry(journal, {
          state: 'cancelled', backup_id: pending.backup_id, payload_sha256: pending.payload_sha256,
          owner_sha256: null, pending: null
        })
        await adapter.appendJournal(entry)
        const confirmed = await readJournal(adapter)
        if (!confirmed.latest || confirmed.latest.record_sha256 !== entry.record_sha256 || confirmed.latest.state !== 'cancelled') throw storageError()
        await adapter.deleteStage(pending.staged_file_name)
      })
    }
  }
}

/** Singleton used by the M4 service and route gate. */
export const personalBackupStore = createPersonalBackupStore()

function makePermit(input: { backup_id: string; payload_sha256: string; target_key: string }, adapter: BackupDataAdapter): BackupRestorePermit {
  return {
    backup_id: input.backup_id,
    payload_sha256: input.payload_sha256,
    target_key: input.target_key,
    async isCurrent() {
      try {
        const journal = await readJournal(adapter)
        const owners = await readOwners(adapter)
        const pending = journal.latest?.state === 'pending' ? journal.latest.pending : null
        return !journal.recoveryRequired && !owners.recoveryRequired && !!pending &&
          pending.backup_id === input.backup_id && pending.payload_sha256 === input.payload_sha256 &&
          pending.current_target === input.target_key && ownerMatchesCurrent(pending, journal.latest, owners.latest)
      } catch { return false }
    }
  }
}

async function withWriteQueue<T>(operation: () => Promise<T>): Promise<T> {
  const queued = backupWriteQueue.then(operation)
  backupWriteQueue = queued.then(() => undefined, () => undefined)
  return queued
}

async function readJournal(adapter: BackupDataAdapter): Promise<JournalSnapshot> {
  const located = (await adapter.listJournal()).sort((left, right) => left.sequence - right.sequence)
  const signature = located.map(locationSignature)
  const cached = journalReadCache.get(adapter)
  if (cached && sameStringList(cached.signature, signature)) {
    const headLocation = located[located.length - 1]
    if (!headLocation) return cached.snapshot
    const head = parseJournal(await readLocated(headLocation))
    if (head && head.record_sha256 === cached.snapshot.latest?.record_sha256) return cached.snapshot
  }
  if (cached && isAppendOnlyExtension(cached.signature, signature, located, cached.snapshot.maxSequence)) {
    const added = located.slice(cached.signature.length)
    const extension = await parseJournalLocations(added)
    const built = buildJournalSnapshot(
      [...cached.snapshot.history, ...extension.entries],
      [...cached.snapshot.corruptSequences, ...extension.corruptSequences],
      Math.max(cached.snapshot.maxSequence, extension.maxSequence),
      located.length
    )
    journalReadCache.set(adapter, { snapshot: built, signature })
    return built
  }
  const full = await parseJournalLocations(located)
  const snapshot = buildJournalSnapshot(full.entries, full.corruptSequences, full.maxSequence, located.length)
  journalReadCache.set(adapter, { snapshot, signature })
  return snapshot
}

async function parseJournalLocations(located: LocatedRecord[]): Promise<{ entries: JournalEntry[]; corruptSequences: number[]; maxSequence: number }> {
  const corrupt = new Set<number>()
  const parsed: JournalEntry[] = []
  let maxSequence = 0
  for (const item of located) {
    if (!Number.isSafeInteger(item.sequence) || item.sequence < 1) throw invalidStoreData()
    maxSequence = Math.max(maxSequence, item.sequence)
    const entry = parseJournal(await readLocated(item))
    if (!entry || entry.sequence !== item.sequence || (item.fileName && item.fileName !== journalFileName(entry))) {
      corrupt.add(item.sequence)
      continue
    }
    parsed.push(entry)
  }
  return { entries: parsed, corruptSequences: [...corrupt], maxSequence }
}

function buildJournalSnapshot(entries: JournalEntry[], corruptSequences: number[], maxSequence: number, locatedCount: number): JournalSnapshot {
  const corrupt = new Set(corruptSequences)
  const parsed = [...entries].sort((left, right) => left.sequence - right.sequence)
  let latest: JournalEntry | null = null
  const history: JournalEntry[] = []
  for (const entry of parsed) {
    if (latest && entry.sequence <= latest.sequence) throw invalidStoreData()
    const gapStart = latest ? latest.sequence + 1 : 1
    const gap = sequenceRange(gapStart, entry.sequence - 1)
    if (entry.previous_sha256 !== (latest?.record_sha256 ?? null) || !sameNumbers(entry.skipped_sequences, gap)) throw invalidStoreData()
    if (gap.some(sequence => !corrupt.has(sequence))) throw invalidStoreData()
    if (latest) validateJournalTransition(latest, entry)
    else if (entry.sequence > 1 && !gap.every(sequence => corrupt.has(sequence))) throw invalidStoreData()
    latest = entry
    history.push(entry)
  }
  const recoveryRequired = [...corrupt].some(sequence => sequence > (latest?.sequence ?? 0)) || (locatedCount > 0 && !latest)
  return { latest, history, maxSequence, corruptSequences: [...corrupt].sort((a, b) => a - b), recoveryRequired }
}

async function readOwners(adapter: BackupDataAdapter): Promise<OwnerSnapshot> {
  const located = (await adapter.listOwners()).sort((left, right) => left.sequence - right.sequence)
  const signature = located.map(locationSignature)
  const cached = ownerReadCache.get(adapter)
  if (cached && sameStringList(cached.signature, signature)) {
    const headLocation = located[located.length - 1]
    if (!headLocation) return cached.snapshot
    const head = parseOwner(await readLocated(headLocation))
    if (head && head.record_sha256 === cached.snapshot.latest?.record_sha256) return cached.snapshot
  }
  if (cached && isAppendOnlyExtension(cached.signature, signature, located, cached.snapshot.maxSequence)) {
    const added = located.slice(cached.signature.length)
    const extension = await parseOwnerLocations(added)
    const built = buildOwnerSnapshot(
      [...cached.snapshot.history, ...extension.entries],
      [...cached.snapshot.corruptSequences, ...extension.corruptSequences],
      Math.max(cached.snapshot.maxSequence, extension.maxSequence),
      located.length
    )
    ownerReadCache.set(adapter, { snapshot: built, signature })
    return built
  }
  const full = await parseOwnerLocations(located)
  const snapshot = buildOwnerSnapshot(full.entries, full.corruptSequences, full.maxSequence, located.length)
  ownerReadCache.set(adapter, { snapshot, signature })
  return snapshot
}

async function parseOwnerLocations(located: LocatedRecord[]): Promise<{ entries: OwnerEntry[]; corruptSequences: number[]; maxSequence: number }> {
  const corrupt = new Set<number>()
  const parsed: OwnerEntry[] = []
  let maxSequence = 0
  for (const item of located) {
    if (!Number.isSafeInteger(item.sequence) || item.sequence < 1) throw invalidStoreData()
    maxSequence = Math.max(maxSequence, item.sequence)
    const entry = parseOwner(await readLocated(item))
    if (!entry || entry.sequence !== item.sequence || (item.fileName && item.fileName !== ownerFileName(entry))) {
      corrupt.add(item.sequence)
      continue
    }
    parsed.push(entry)
  }
  return { entries: parsed, corruptSequences: [...corrupt], maxSequence }
}

function buildOwnerSnapshot(entries: OwnerEntry[], corruptSequences: number[], maxSequence: number, locatedCount: number): OwnerSnapshot {
  const corrupt = new Set(corruptSequences)
  const parsed = [...entries].sort((left, right) => left.sequence - right.sequence)
  let latest: OwnerEntry | null = null
  const history: OwnerEntry[] = []
  for (const entry of parsed) {
    if (latest && entry.sequence <= latest.sequence) throw invalidStoreData()
    const gapStart = latest ? latest.sequence + 1 : 1
    const gap = sequenceRange(gapStart, entry.sequence - 1)
    if (entry.previous_sha256 !== (latest?.record_sha256 ?? null) || !sameNumbers(entry.skipped_sequences, gap)) throw invalidStoreData()
    if (gap.some(sequence => !corrupt.has(sequence))) throw invalidStoreData()
    if (!latest && entry.sequence > 1 && !gap.every(sequence => corrupt.has(sequence))) throw invalidStoreData()
    latest = entry
    history.push(entry)
  }
  const recoveryRequired = [...corrupt].some(sequence => sequence > (latest?.sequence ?? 0)) || (locatedCount > 0 && !latest)
  return { latest, history, maxSequence, corruptSequences: [...corrupt].sort((a, b) => a - b), recoveryRequired }
}

async function readLocated(location: LocatedRecord): Promise<unknown> {
  if (Object.prototype.hasOwnProperty.call(location, 'raw')) return location.raw
  if (location.load) return await location.load()
  return undefined
}

function locationSignature(location: LocatedRecord): string {
  if (location.fileName) return `${location.sequence}/${location.fileName}`
  let rawDigest = ''
  try { rawDigest = sha256Hex(new TextEncoder().encode(JSON.stringify(location.raw))) }
  catch { rawDigest = 'unreadable' }
  return `${location.sequence}/${rawDigest}`
}

function sameStringList(left: readonly string[], right: readonly string[]): boolean {
  return left.length === right.length && left.every((value, index) => value === right[index])
}

function isAppendOnlyExtension(
  previousSignature: readonly string[],
  currentSignature: readonly string[],
  currentLocations: readonly LocatedRecord[],
  previousMaxSequence: number
): boolean {
  if (currentSignature.length <= previousSignature.length) return false
  if (!previousSignature.every((value, index) => currentSignature[index] === value)) return false
  return currentLocations.slice(previousSignature.length).every(location => location.sequence > previousMaxSequence)
}

function makeJournalEntry(
  snapshot: JournalSnapshot,
  input: Pick<JournalEntryBody, 'state' | 'backup_id' | 'payload_sha256' | 'owner_sha256' | 'pending'>
): JournalEntry {
  const sequence = snapshot.maxSequence + 1
  const latestSequence = snapshot.latest?.sequence ?? 0
  const skipped = snapshot.corruptSequences.filter(value => value > latestSequence && value < sequence)
  return sealRecord({
    schema_version: 1,
    sequence,
    previous_sha256: snapshot.latest?.record_sha256 ?? null,
    skipped_sequences: skipped,
    state: input.state,
    backup_id: input.backup_id,
    payload_sha256: input.payload_sha256,
    owner_sha256: input.owner_sha256,
    pending: input.pending ? clonePending(input.pending) : null
  })
}

function makeOwnerEntry(
  snapshot: OwnerSnapshot,
  input: Pick<OwnerEntryBody, 'backup_id' | 'payload_sha256' | 'target_key' | 'base_pending_sha256'>
): OwnerEntry {
  const sequence = snapshot.maxSequence + 1
  const latestSequence = snapshot.latest?.sequence ?? 0
  const skipped = snapshot.corruptSequences.filter(value => value > latestSequence && value < sequence)
  return sealRecord({
    schema_version: 1,
    sequence,
    previous_sha256: snapshot.latest?.record_sha256 ?? null,
    skipped_sequences: skipped,
    backup_id: input.backup_id,
    payload_sha256: input.payload_sha256,
    target_key: input.target_key,
    base_pending_sha256: input.base_pending_sha256
  })
}

function parseJournal(input: unknown): JournalEntry | null {
  const value = parseRawRecord(input)
  if (!value) return null
  if ('schema_version' in value && value.schema_version !== 1) throw unsupportedStoreData()
  const keys = ['schema_version', 'sequence', 'previous_sha256', 'skipped_sequences', 'state', 'backup_id', 'payload_sha256', 'owner_sha256', 'pending', 'record_sha256']
  if (!exactKeys(value, keys) || value.schema_version !== 1 || !isSequence(value.sequence) ||
      !(value.previous_sha256 === null || isSha256(value.previous_sha256)) || !isSequenceList(value.skipped_sequences) ||
      !['pending', 'completed', 'cancelled'].includes(String(value.state)) || !isUuid(value.backup_id) ||
      !isSha256(value.payload_sha256) || !(value.owner_sha256 === null || isSha256(value.owner_sha256)) || !isSha256(value.record_sha256)) {
    throw invalidStoreData()
  }
  let pending: PendingPersonalBackupImport | null
  try { pending = value.pending === null ? null : assertPending(value.pending) }
  catch (error) {
    if (error instanceof BackupStoreError && error.code === 'backup_unsupported') throw error
    throw invalidStoreData()
  }
  const body = {
    schema_version: 1 as const,
    sequence: value.sequence,
    previous_sha256: value.previous_sha256,
    skipped_sequences: value.skipped_sequences,
    state: value.state as JournalState,
    backup_id: value.backup_id,
    payload_sha256: value.payload_sha256,
    owner_sha256: value.owner_sha256,
    pending
  }
  if (recordHash(body) !== value.record_sha256) return null
  if ((body.state === 'pending') !== (pending !== null)) throw invalidStoreData()
  if (pending && (pending.backup_id !== body.backup_id || pending.payload_sha256 !== body.payload_sha256)) throw invalidStoreData()
  if (pending && ((pending.current_target === null) !== (body.owner_sha256 === null))) throw invalidStoreData()
  if (body.state !== 'pending' && body.owner_sha256 !== null) throw invalidStoreData()
  return { ...body, record_sha256: value.record_sha256 }
}

function parseOwner(input: unknown): OwnerEntry | null {
  const value = parseRawRecord(input)
  if (!value) return null
  if ('schema_version' in value && value.schema_version !== 1) throw unsupportedStoreData()
  const keys = ['schema_version', 'sequence', 'previous_sha256', 'skipped_sequences', 'backup_id', 'payload_sha256', 'target_key', 'base_pending_sha256', 'record_sha256']
  if (!exactKeys(value, keys) || value.schema_version !== 1 || !isSequence(value.sequence) ||
      !(value.previous_sha256 === null || isSha256(value.previous_sha256)) || !isSequenceList(value.skipped_sequences) ||
      !isUuid(value.backup_id) || !isSha256(value.payload_sha256) || !validTargetKey(value.target_key) ||
      !isSha256(value.base_pending_sha256) || !isSha256(value.record_sha256)) throw invalidStoreData()
  const body = {
    schema_version: 1 as const,
    sequence: value.sequence,
    previous_sha256: value.previous_sha256,
    skipped_sequences: value.skipped_sequences,
    backup_id: value.backup_id,
    payload_sha256: value.payload_sha256,
    target_key: value.target_key,
    base_pending_sha256: value.base_pending_sha256
  }
  if (recordHash(body) !== value.record_sha256) return null
  return { ...body, record_sha256: value.record_sha256 }
}

function validateJournalTransition(previous: JournalEntry, next: JournalEntry): void {
  if (previous.state === 'pending') {
    if (next.backup_id !== previous.backup_id || next.payload_sha256 !== previous.payload_sha256) throw invalidStoreData()
    if (next.state === 'pending') {
      const before = previous.pending!
      const after = next.pending!
      if (!samePendingIdentity(before, after)) throw invalidStoreData()
      validatePendingTransition(before, after, true)
      if (before.current_target !== after.current_target && after.current_target !== null && next.owner_sha256 === null) throw invalidStoreData()
    } else if (next.pending !== null) throw invalidStoreData()
  } else if (next.state !== 'pending' || !next.pending) {
    // Terminal journal entries are stable until a fresh explicit restore begins.
    if (next.backup_id === previous.backup_id && next.payload_sha256 === previous.payload_sha256) throw invalidStoreData()
  }
}

function ownerMatchesCurrent(pending: PendingPersonalBackupImport, journal: JournalEntry | null, owner: OwnerEntry | null): boolean {
  return !!journal && !!owner && !!pending.current_target && journal.owner_sha256 === owner.record_sha256 &&
    owner.backup_id === pending.backup_id && owner.payload_sha256 === pending.payload_sha256 && owner.target_key === pending.current_target
}

/**
 * Permit only a torn first begin or a torn new begin after a durable terminal
 * journal. A valid pending/owner chain, owner-ahead intent, or unknown schema
 * never becomes an empty target merely because a pending object is unavailable.
 */
function canRebuildInitialJournal(journal: JournalSnapshot, owners: OwnerSnapshot): boolean {
  if (!journal.recoveryRequired || owners.recoveryRequired) return false
  if (journal.latest?.state === 'pending') return false
  if (!journal.latest) return owners.history.length === 0
  if (journal.latest.state !== 'completed' && journal.latest.state !== 'cancelled') return false
  if (owners.latest?.base_pending_sha256 === journal.latest.record_sha256) return false
  return true
}

function assertPending(input: unknown): PendingPersonalBackupImport {
  if (!isObject(input)) throw invalidStoreData()
  if ('schema_version' in input && input.schema_version !== 1) throw unsupportedStoreData()
  const keys = [
    'schema_version', 'backup_id', 'payload_sha256', 'file_sha256', 'file_size', 'staged_file_name', 'phase', 'current_target',
    'snapshot_index', 'notebook_revision_index', 'notebook_receipt_index', 'inbox_draft_index', 'inbox_asset_index',
    'inbox_submission_index', 'inbox_outcome_index', 'inbox_receipt_index', 'inbox_status_index', 'inbox_deletion_index', 'created_at', 'updated_at'
  ]
  if (!exactKeys(input, keys) || input.schema_version !== 1 || !isUuid(input.backup_id) || !isSha256(input.payload_sha256) ||
      !isSha256(input.file_sha256) || !isBackupFileSize(input.file_size) ||
      typeof input.staged_file_name !== 'string' || input.staged_file_name !== stagedFileName(input.backup_id, input.file_sha256) ||
      !['staged', 'snapshots', 'notebooks', 'inbox', 'verify'].includes(String(input.phase)) ||
      !(input.current_target === null || validTargetKey(input.current_target)) ||
      !isNonNegativeInteger(input.snapshot_index) || !isNonNegativeInteger(input.notebook_revision_index) ||
      !isNonNegativeInteger(input.notebook_receipt_index) || !isNonNegativeInteger(input.inbox_draft_index) ||
      !isNonNegativeInteger(input.inbox_asset_index) || !isNonNegativeInteger(input.inbox_submission_index) ||
      !isNonNegativeInteger(input.inbox_outcome_index) || !isNonNegativeInteger(input.inbox_receipt_index) ||
      !isNonNegativeInteger(input.inbox_status_index) || !isNonNegativeInteger(input.inbox_deletion_index) ||
      !isTimestamp(input.created_at) || !isTimestamp(input.updated_at) || Date.parse(input.updated_at) < Date.parse(input.created_at)) {
    throw invalidStoreData()
  }
  return {
    schema_version: 1,
    backup_id: input.backup_id,
    payload_sha256: input.payload_sha256,
    file_sha256: input.file_sha256,
    file_size: input.file_size,
    staged_file_name: input.staged_file_name,
    phase: input.phase as PendingPersonalBackupImport['phase'],
    current_target: input.current_target as string | null,
    snapshot_index: input.snapshot_index,
    notebook_revision_index: input.notebook_revision_index,
    notebook_receipt_index: input.notebook_receipt_index,
    inbox_draft_index: input.inbox_draft_index,
    inbox_asset_index: input.inbox_asset_index,
    inbox_submission_index: input.inbox_submission_index,
    inbox_outcome_index: input.inbox_outcome_index,
    inbox_receipt_index: input.inbox_receipt_index,
    inbox_status_index: input.inbox_status_index,
    inbox_deletion_index: input.inbox_deletion_index,
    created_at: input.created_at,
    updated_at: input.updated_at
  }
}

function assertReceipt(input: unknown): PersonalBackupImportReceipt {
  if (!isObject(input)) throw invalidStoreData()
  const keys = ['schema_version', 'backup_id', 'payload_sha256', 'restored_at', 'status']
  if (!exactKeys(input, keys) || input.schema_version !== 1 || !isUuid(input.backup_id) || !isSha256(input.payload_sha256) ||
      !isTimestamp(input.restored_at) || input.status !== 'restored') throw invalidStoreData()
  return { schema_version: 1, backup_id: input.backup_id, payload_sha256: input.payload_sha256, restored_at: input.restored_at, status: 'restored' }
}

function assertReceiptRecord(input: unknown): ReceiptFile {
  if (typeof input === 'string') {
    try {
      assertNoDuplicateJsonKeys(input)
      input = JSON.parse(input) as unknown
    } catch { throw invalidStoreData() }
  }
  if (!isObject(input)) throw invalidStoreData()
  if ('storage_schema_version' in input && input.storage_schema_version !== 1) throw unsupportedStoreData()
  if ('schema_version' in input && input.schema_version !== 1) throw unsupportedStoreData()
  if (!exactKeys(input, ['storage_schema_version', 'schema_version', 'backup_id', 'payload_sha256', 'restored_at', 'status']) || input.storage_schema_version !== 1) {
    throw invalidStoreData()
  }
  const receipt = assertReceipt({
    schema_version: input.schema_version,
    backup_id: input.backup_id,
    payload_sha256: input.payload_sha256,
    restored_at: input.restored_at,
    status: input.status
  })
  return { storage_schema_version: 1, ...receipt }
}

function validateStagedRecord(input: unknown): StagedPackage {
  if (!isObject(input)) throw invalidStoreData()
  if ('storage_schema_version' in input && input.storage_schema_version !== 1) throw unsupportedStoreData()
  const keys = ['storage_schema_version', 'file_name', 'backup_id', 'payload_sha256', 'file_sha256', 'file_size', 'bytes']
  if (!exactKeys(input, keys) || input.storage_schema_version !== 1 || !isUuid(input.backup_id) || !isSha256(input.payload_sha256) ||
      !isSha256(input.file_sha256) || !Number.isSafeInteger(input.file_size) || Number(input.file_size) < 1 || Number(input.file_size) > MAX_BACKUP_BYTES ||
      input.file_name !== stagedFileName(input.backup_id, input.file_sha256) || !(input.bytes instanceof Blob || input.bytes instanceof Uint8Array)) {
    throw invalidStoreData()
  }
  return input as unknown as StagedPackage
}

/**
 * A missing/torn sidecar in the fixed M4 stage path can be rebuilt from the
 * caller's independently verified bytes and UUID+file-SHA filename. A parsed
 * future version, unknown field set, or different package identity is never
 * overwritten.
 */
function assertStageMetadataOwner(raw: string | null, expected: StagedPackage): void {
  if (raw === null) return
  let input: unknown
  try { input = JSON.parse(raw) as unknown }
  catch { return } // A truncated first write is recoverable only at this fixed package path.
  if (!isObject(input)) throw invalidStoreData()
  if ('storage_schema_version' in input && input.storage_schema_version !== 1) throw unsupportedStoreData()
  if ('schema_version' in input && input.schema_version !== 1) throw unsupportedStoreData()
  const keys = ['storage_schema_version', 'file_name', 'backup_id', 'payload_sha256', 'file_sha256', 'file_size']
  if (!exactKeys(input, keys) || input.storage_schema_version !== 1) throw invalidStoreData()
  if (input.file_name !== expected.file_name || input.backup_id !== expected.backup_id ||
      input.payload_sha256 !== expected.payload_sha256 || input.file_sha256 !== expected.file_sha256) throw conflictError()
}

function assertStagedRecordOwner(input: unknown, expected: StagedPackage): void {
  if (!isObject(input)) throw invalidStoreData()
  if ('storage_schema_version' in input && input.storage_schema_version !== 1) throw unsupportedStoreData()
  if ('schema_version' in input && input.schema_version !== 1) throw unsupportedStoreData()
  const keys = ['storage_schema_version', 'file_name', 'backup_id', 'payload_sha256', 'file_sha256', 'file_size', 'bytes']
  if (!exactKeys(input, keys) || input.storage_schema_version !== 1) throw invalidStoreData()
  if (input.file_name !== expected.file_name || input.backup_id !== expected.backup_id ||
      input.payload_sha256 !== expected.payload_sha256 || input.file_sha256 !== expected.file_sha256) throw conflictError()
}

async function stageBytes(record: StagedPackage): Promise<Uint8Array> {
  const checked = validateStagedRecord(record)
  if (checked.bytes instanceof Blob) {
    if (checked.bytes.size !== checked.file_size) throw invalidStoreData()
    return new Uint8Array(await checked.bytes.arrayBuffer())
  }
  if (checked.bytes.byteLength !== checked.file_size) throw invalidStoreData()
  return checked.bytes.slice()
}

function validateStageInput(input: { backup_id: string; payload_sha256: string; file_sha256: string; file_size: number; bytes: Uint8Array }, fileName: string): void {
  requireUuid(input.backup_id)
  requireSha256(input.payload_sha256)
  requireExpectedFile(input.file_size, input.file_sha256)
  if (!STAGED_FILE_PATTERN.test(fileName) || input.bytes.byteLength !== input.file_size || sha256Hex(input.bytes) !== input.file_sha256) throw invalidStoreData()
}

function sameStagedPackage(left: StagedPackage, right: StagedPackage): boolean {
  return left.storage_schema_version === right.storage_schema_version && left.file_name === right.file_name &&
    left.backup_id === right.backup_id && left.payload_sha256 === right.payload_sha256 &&
    left.file_sha256 === right.file_sha256 && left.file_size === right.file_size
}

function samePendingStage(stage: StagedPackage, pending: PendingPersonalBackupImport): boolean {
  return stage.file_name === pending.staged_file_name && stage.backup_id === pending.backup_id &&
    stage.payload_sha256 === pending.payload_sha256 && stage.file_sha256 === pending.file_sha256 && stage.file_size === pending.file_size
}

function samePendingIdentity(left: PendingPersonalBackupImport, right: PendingPersonalBackupImport): boolean {
  return left.backup_id === right.backup_id && left.payload_sha256 === right.payload_sha256 &&
    left.file_sha256 === right.file_sha256 && left.file_size === right.file_size && left.staged_file_name === right.staged_file_name &&
    left.created_at === right.created_at
}

function samePending(left: PendingPersonalBackupImport, right: PendingPersonalBackupImport): boolean {
  return JSON.stringify(left) === JSON.stringify(right)
}

function clonePending(pending: PendingPersonalBackupImport): PendingPersonalBackupImport {
  return { ...pending }
}

function validatePendingTransition(previous: PendingPersonalBackupImport, next: PendingPersonalBackupImport, allowTargetChange: boolean): void {
  if (!samePendingIdentity(previous, next) || !allowTargetChange && previous.current_target !== next.current_target) throw invalidStoreData()
  const phaseOrder: Record<PendingPersonalBackupImport['phase'], number> = { staged: 0, snapshots: 1, notebooks: 2, inbox: 3, verify: 4 }
  if (phaseOrder[next.phase] < phaseOrder[previous.phase]) throw invalidStoreData()
  const indexes = [
    ['snapshot_index', previous.snapshot_index, next.snapshot_index],
    ['notebook_revision_index', previous.notebook_revision_index, next.notebook_revision_index],
    ['notebook_receipt_index', previous.notebook_receipt_index, next.notebook_receipt_index],
    ['inbox_draft_index', previous.inbox_draft_index, next.inbox_draft_index],
    ['inbox_asset_index', previous.inbox_asset_index, next.inbox_asset_index],
    ['inbox_submission_index', previous.inbox_submission_index, next.inbox_submission_index],
    ['inbox_outcome_index', previous.inbox_outcome_index, next.inbox_outcome_index],
    ['inbox_receipt_index', previous.inbox_receipt_index, next.inbox_receipt_index],
    ['inbox_status_index', previous.inbox_status_index, next.inbox_status_index],
    ['inbox_deletion_index', previous.inbox_deletion_index, next.inbox_deletion_index]
  ] as const
  if (indexes.some(([, before, after]) => after < before)) throw invalidStoreData()
  if (Date.parse(next.updated_at) < Date.parse(previous.updated_at)) throw invalidStoreData()
}

function allIndexesZero(pending: PendingPersonalBackupImport): boolean {
  return pending.snapshot_index === 0 && pending.notebook_revision_index === 0 && pending.notebook_receipt_index === 0 &&
    pending.inbox_draft_index === 0 && pending.inbox_asset_index === 0 && pending.inbox_submission_index === 0 &&
    pending.inbox_outcome_index === 0 && pending.inbox_receipt_index === 0 && pending.inbox_status_index === 0 && pending.inbox_deletion_index === 0
}

function receiptValue(record: ReceiptFile): PersonalBackupImportReceipt {
  return { schema_version: 1, backup_id: record.backup_id, payload_sha256: record.payload_sha256, restored_at: record.restored_at, status: 'restored' }
}

function sealRecord<T extends object>(body: T): T & { record_sha256: string } {
  return { ...body, record_sha256: recordHash(body) }
}

function recordHash(body: object): string {
  return sha256Hex(new TextEncoder().encode(JSON.stringify(body)))
}

function journalFileName(entry: JournalEntry): string {
  return `j${String(entry.sequence).padStart(12, '0')}-${entry.record_sha256}.json`
}

function ownerFileName(entry: OwnerEntry): string {
  return `o${String(entry.sequence).padStart(12, '0')}-${entry.record_sha256}.json`
}

function stagedFileName(backupId: string, fileSha256: string): string {
  return `${backupId}-${fileSha256}.json`
}

function requireStagedFileName(fileName: string): void {
  if (typeof fileName !== 'string' || !STAGED_FILE_PATTERN.test(fileName)) throw invalidStoreData()
}

function requireExportFileName(fileName: string): void {
  if (typeof fileName !== 'string' || !EXPORT_FILE_PATTERN.test(fileName)) throw invalidStoreData()
}

function requireExpectedFile(size: number, sha256: string): void {
  if (!Number.isSafeInteger(size) || size < 1 || size > MAX_BACKUP_BYTES || !isSha256(sha256)) throw invalidStoreData()
}

function requireUuid(value: string): void {
  if (!isUuid(value)) throw invalidStoreData()
}

function requireSha256(value: string): void {
  if (!isSha256(value)) throw invalidStoreData()
}

function requireTargetKey(value: string): void {
  if (!validTargetKey(value)) throw invalidStoreData()
}

function validTargetKey(value: unknown): value is string {
  return typeof value === 'string' && value.length >= 1 && value.length <= 512 && !/[\u0000-\u001f\u007f]/.test(value)
}

function isUuid(value: unknown): value is string {
  return typeof value === 'string' && UUID_PATTERN.test(value)
}

function isSha256(value: unknown): value is string {
  return typeof value === 'string' && SHA256_PATTERN.test(value)
}

function isSequence(value: unknown): value is number {
  return Number.isSafeInteger(value) && Number(value) > 0
}

function isNonNegativeInteger(value: unknown): value is number {
  return Number.isSafeInteger(value) && Number(value) >= 0
}

function isBackupFileSize(value: unknown): value is number {
  return Number.isSafeInteger(value) && Number(value) >= 1 && Number(value) <= MAX_BACKUP_BYTES
}

function isSequenceList(value: unknown): value is number[] {
  return Array.isArray(value) && value.every(isSequence) && value.every((item, index) => index === 0 || item > value[index - 1]!)
}

function isTimestamp(value: unknown): value is string {
  return typeof value === 'string' && /^\d{4}-\d{2}-\d{2}T.+(?:Z|[+-]\d{2}:\d{2})$/i.test(value) && Number.isFinite(Date.parse(value))
}

function exactKeys(value: Record<string, unknown>, expected: string[]): boolean {
  const actual = Object.keys(value).sort()
  return actual.length === expected.length && actual.every((key, index) => key === [...expected].sort()[index])
}

function isObject(value: unknown): value is Record<string, unknown> {
  return !!value && typeof value === 'object' && !Array.isArray(value)
}

function parseRawRecord(input: unknown): Record<string, unknown> | null {
  if (typeof input === 'string') {
    try {
      const parsed: unknown = JSON.parse(input)
      return isObject(parsed) ? parsed : null
    } catch { return null }
  }
  return isObject(input) ? input : null
}

function sequenceRange(start: number, end: number): number[] {
  const result: number[] = []
  for (let sequence = start; sequence <= end; sequence += 1) result.push(sequence)
  return result
}

function sameNumbers(left: readonly number[], right: readonly number[]): boolean {
  return left.length === right.length && left.every((value, index) => value === right[index])
}

function sha256Hex(bytes: Uint8Array): string {
  return bytesToHex(sha256(bytes))
}

function bytesEqual(left: Uint8Array, right: Uint8Array): boolean {
  if (left.byteLength !== right.byteLength) return false
  let difference = 0
  for (let index = 0; index < left.byteLength; index += 1) difference |= left[index]! ^ right[index]!
  return difference === 0
}

function invalidStoreData(): BackupStoreError {
  return new BackupStoreError('backup_invalid', '本机备份状态或文件未通过校验。')
}

function unsupportedStoreData(): BackupStoreError {
  return new BackupStoreError('backup_unsupported', '本机备份状态包含不支持的版本。')
}

function conflictError(): BackupStoreError {
  return new BackupStoreError('backup_conflict', '本机已有不同备份内容，原文件未覆盖。')
}

function pendingError(): BackupStoreError {
  return new BackupStoreError('backup_pending', '本机绑定了另一份未完成恢复，必须继续原备份。')
}

function storageError(_cause?: unknown): BackupStoreError {
  return new BackupStoreError('backup_storage', '本机私有备份存储暂时不可用。')
}

function isNotFound(error: unknown): boolean {
  if (!error) return false
  const value = error as { code?: unknown; message?: unknown }
  if (typeof value.code === 'string' && ['ENOENT', 'NotFoundError', 'FILE_NOT_FOUND'].includes(value.code)) return true
  return typeof value.message === 'string' && /not found|does not exist|no such file/i.test(value.message)
}

function isConstraint(error: DOMException | null): boolean {
  return !!error && (error.name === 'ConstraintError' || /constraint/i.test(error.message))
}

function parentPath(path: string): string {
  const index = path.lastIndexOf('/')
  if (index <= 0) throw invalidStoreData()
  return path.slice(0, index)
}

function fileName(path: string): string {
  return path.slice(path.lastIndexOf('/') + 1)
}

let stageCounter = 0
function newStageId(): string {
  const bytes = new Uint8Array(8)
  try { globalThis.crypto.getRandomValues(bytes) } catch { /* The timestamp/counter still makes a unique temp name. */ }
  return `${Date.now().toString(36)}-${++stageCounter}-${[...bytes].map(byte => byte.toString(16).padStart(2, '0')).join('')}`
}

function findLast<T>(items: readonly T[], predicate: (item: T) => boolean): T | undefined {
  for (let index = items.length - 1; index >= 0; index -= 1) if (predicate(items[index]!)) return items[index]
  return undefined
}
