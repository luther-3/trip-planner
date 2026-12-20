import { Directory, Encoding } from '@capacitor/filesystem'
import type { FilesystemPlugin } from '@capacitor/filesystem'
import { mobilePlatform } from './platform'
import {
  assertSnapshotWire,
  assertStoredSnapshotRecord,
  normalizeSnapshotUuid,
  SnapshotValidationError
} from './snapshot-validation'
import type {
  SavedTripSummary,
  SnapshotCommitContext,
  SnapshotPayload,
  SnapshotScanResult,
  SnapshotTripReadResult,
  SnapshotWire,
  StoredSnapshotRecord
} from './snapshot-types'
import type { BackupRestorePermit, PersonalBackupExportBudget } from './backup-types'
import { assertNoDuplicateJsonKeys, BackupValidationError, chargeBackupRecord, createBackupExportBudget, MAX_PERSONAL_BACKUP_FILE_BYTES, snapshotRestoreTargetKey } from './backup-validation'

export const SNAPSHOT_DATABASE_NAME = 'trip-planner.mobile.snapshots.v1'
export const SNAPSHOT_OBJECT_STORE = 'snapshots'
const SNAPSHOT_DATABASE_VERSION = 1
const SNAPSHOT_ROOT = 'trip-planner/mobile-snapshots/v1'
const MAX_LOCAL_RECORD_BYTES = 8 * 1024 * 1024
let nativeCommitQueue: Promise<void> = Promise.resolve()

export type SnapshotStoreErrorCode =
  | 'storage_unavailable'
  | 'storage_write_failed'
  | 'storage_readback_failed'
  | 'snapshot_conflict'
  | 'session_changed'
  | 'unsupported_schema'
  | 'invalid_snapshot'

export class SnapshotStoreError extends Error {
  constructor(readonly code: SnapshotStoreErrorCode, message: string) {
    super(message)
    this.name = 'SnapshotStoreError'
  }
}

export interface SnapshotStore {
  scan(): Promise<SnapshotScanResult>
  readTrip(serverId: string, tripId: string): Promise<SnapshotTripReadResult>
  save(wire: SnapshotWire, context: SnapshotCommitContext): Promise<StoredSnapshotRecord>
  /** Strict M4 enumeration of every committed immutable snapshot, not just the latest per trip. */
  exportAll(budget?: PersonalBackupExportBudget): Promise<StoredSnapshotRecord[]>
  /** M4-only append of an already validated immutable record; never refreshes saved_at or overwrites. */
  restoreRecord(record: StoredSnapshotRecord, permit: BackupRestorePermit): Promise<StoredSnapshotRecord>
}

interface LoadedRecord {
  record: StoredSnapshotRecord
  payload: SnapshotPayload
}

export function createSnapshotStore(): SnapshotStore {
  if (mobilePlatform.isNative()) return createFilesystemSnapshotStore(mobilePlatform.filesystem)
  return createIndexedDbSnapshotStore()
}

export function createFilesystemSnapshotStore(
  filesystem: FilesystemPlugin,
  options: { directory?: Directory; root?: string } = {}
): SnapshotStore {
  const directory = options.directory ?? Directory.Data
  const root = options.root ?? SNAPSHOT_ROOT

  async function ensureDirectory(path: string): Promise<void> {
    try {
      const current = await filesystem.stat({ path, directory })
      if (current.type !== 'directory') throw new SnapshotStoreError('storage_unavailable', '行程存储目录类型不正确')
    } catch (error) {
      if (!isNotFound(error)) throw storageUnavailable(error)
      try {
        await filesystem.mkdir({ path, directory, recursive: true })
      } catch (mkdirError) {
        throw storageUnavailable(mkdirError)
      }
    }
  }

  async function readRecord(path: string, serverId: string, tripId: string, strictPortable = false): Promise<LoadedRecord> {
    let stat: Awaited<ReturnType<FilesystemPlugin['stat']>>
    try { stat = await filesystem.stat({ path, directory }) }
    catch (error) {
      if (isNotFound(error)) throw error
      throw storageUnavailable(error)
    }
    if (stat.type !== 'file' || !Number.isFinite(stat.size) || stat.size < 0 || stat.size > MAX_LOCAL_RECORD_BYTES) {
      throw new SnapshotStoreError('invalid_snapshot', '离线行程文件大小或类型无效')
    }
    let result: Awaited<ReturnType<FilesystemPlugin['readFile']>>
    try { result = await filesystem.readFile({ path, directory, encoding: Encoding.UTF8 }) }
    catch (error) {
      if (isNotFound(error)) throw error
      throw storageUnavailable(error)
    }
    if (typeof result.data !== 'string') throw new SnapshotStoreError('invalid_snapshot', '离线行程文件不是有效文本')
    let parsed: unknown
    try { parsed = JSON.parse(result.data) as unknown }
    catch { throw new SnapshotStoreError('invalid_snapshot', '离线行程文件无法解析') }
    if (strictPortable) assertSnapshotJsonWithoutDuplicates(result.data, '离线行程记录包含重复JSON字段')
    let validated: ReturnType<typeof assertStoredSnapshotRecord>
    try {
      validated = assertStoredSnapshotRecord(parsed, { server_id: serverId, trip_id: tripId })
    } catch (error) {
      throw fromValidationError(error)
    }
    if (strictPortable) assertSnapshotJsonWithoutDuplicates(validated.record.wire.payload_json, '离线行程wire包含重复JSON字段')
    return { record: validated.record, payload: validated.payload }
  }

  async function readRecordUnbound(path: string): Promise<LoadedRecord> {
    const stat = await filesystem.stat({ path, directory })
    if (stat.type !== 'file' || !Number.isFinite(stat.size) || stat.size < 0 || stat.size > MAX_LOCAL_RECORD_BYTES) {
      throw new SnapshotStoreError('invalid_snapshot', '恢复目标快照文件大小或类型无效')
    }
    const result = await filesystem.readFile({ path, directory, encoding: Encoding.UTF8 })
    if (typeof result.data !== 'string') throw new SnapshotStoreError('invalid_snapshot', '恢复目标快照不是有效文本')
    let parsed: unknown
    try { parsed = JSON.parse(result.data) as unknown }
    catch { throw new SnapshotStoreError('invalid_snapshot', '恢复目标快照JSON无法解析') }
    assertSnapshotJsonWithoutDuplicates(result.data, '恢复目标快照包含重复JSON字段')
    let validated: ReturnType<typeof assertStoredSnapshotRecord>
    try {
      validated = assertStoredSnapshotRecord(parsed)
    } catch (error) {
      // This unbound decode is used only by M4's owned-target repair check. Keep
      // future schemas distinct from malformed data so a permitted repair can
      // never delete a valid record written by a newer app version.
      if (error instanceof SnapshotValidationError && error.code === 'unsupported_schema') {
        throw new SnapshotStoreError('unsupported_schema', '恢复目标包含较新版本的行程记录，已保留原文件。')
      }
      throw fromValidationError(error)
    }
    assertSnapshotJsonWithoutDuplicates(validated.record.wire.payload_json, '恢复目标wire包含重复JSON字段')
    return { record: validated.record, payload: validated.payload }
  }

  async function scanAll(strictExport = false, budget?: PersonalBackupExportBudget): Promise<{ records: LoadedRecord[]; invalidCount: number; fileCount: number }> {
    if (strictExport) {
      try {
        const entry = await filesystem.stat({ path: root, directory })
        if (entry.type !== 'directory') throw new SnapshotStoreError('invalid_snapshot', '离线行程根目录类型未知，无法完整导出')
      } catch (error) {
        if (isNotFound(error)) return { records: [], invalidCount: 0, fileCount: 0 }
        throw storageUnavailable(error)
      }
    } else await ensureDirectory(root)
    let servers: Array<{ name: string; type: string }>
    try {
      servers = (await filesystem.readdir({ path: root, directory })).files
    } catch (error) {
      throw storageUnavailable(error)
    }

    const records: LoadedRecord[] = []
    let invalidCount = 0
    let fileCount = 0

    for (const server of servers) {
      const serverId = normalizeSnapshotUuid(server.name)
      if (server.type !== 'directory' || !serverId) {
        invalidCount += 1
        continue
      }
      let trips: Array<{ name: string; type: string }>
      try {
        trips = (await filesystem.readdir({ path: `${root}/${server.name}`, directory })).files
      } catch (error) {
        throw storageUnavailable(error)
      }

      for (const trip of trips) {
        const tripId = normalizeSnapshotUuid(trip.name)
        if (trip.type !== 'directory' || !tripId) {
          invalidCount += 1
          continue
        }
        let files: Array<{ name: string; type: string }>
        try {
          files = (await filesystem.readdir({ path: `${root}/${server.name}/${trip.name}`, directory })).files
        } catch (error) {
          throw storageUnavailable(error)
        }

        for (const file of files) {
          if (file.name.startsWith('.')) continue
          if (file.type !== 'file' || !file.name.endsWith('.json')) {
            if (strictExport) invalidCount += 1
            continue
          }
          fileCount += 1
          if (!isFinalSnapshotName(file.name)) {
            invalidCount += 1
            continue
          }
          const path = `${root}/${server.name}/${trip.name}/${file.name}`
          try {
            if (strictExport) {
              const stat = await filesystem.stat({ path, directory })
              if (stat.type !== 'file' || !Number.isSafeInteger(stat.size) || stat.size < 0 ||
                  (budget && budget.serialized_record_bytes + stat.size > MAX_PERSONAL_BACKUP_FILE_BYTES)) {
                throw new BackupValidationError('limit_exceeded', '快照历史已超过64 MiB备份读取预算')
              }
            }
            const loaded = await readRecord(path, serverId, tripId, strictExport)
            if (file.name !== snapshotFileName(loaded.payload, loaded.record.wire.payload_sha256)) {
              invalidCount += 1
              continue
            }
            if (strictExport && budget) chargeBackupRecord(budget, loaded.record)
            records.push(loaded)
          } catch (error) {
            if (error instanceof BackupValidationError) throw error
            if (isNotFound(error) || (error instanceof SnapshotStoreError && error.code === 'invalid_snapshot')) {
              invalidCount += 1
              continue
            }
            throw storageUnavailable(error)
          }
        }
      }
    }
    return { records, invalidCount, fileCount }
  }

  return {
    async scan(): Promise<SnapshotScanResult> {
      const { records, invalidCount, fileCount } = await scanAll()
      return {
        trips: latestSummaries(records),
        invalid_count: invalidCount,
        file_count: fileCount
      }
    },

    async readTrip(serverId: string, tripId: string): Promise<SnapshotTripReadResult> {
      const normalizedServerId = requireUuid(serverId)
      const normalizedTripId = requireUuid(tripId)
      const scan = await scanAll()
      const current = latestRecord(scan.records.filter(({ payload }) =>
        payload.server_id === normalizedServerId && payload.trip_id === normalizedTripId
      ))
      return {
        record: current?.record ?? null,
        payload: current?.payload ?? null,
        invalid_count: scan.invalidCount,
        file_count: scan.fileCount
      }
    },

    async save(wire: SnapshotWire, context: SnapshotCommitContext): Promise<StoredSnapshotRecord> {
      const identity = expectedIdentity(context)
      const { wire: validWire, payload } = validateWire(wire, identity)
      return withNativeCommitLock(async () => {
        const key = snapshotFileName(payload, validWire.payload_sha256)
        const tripDirectory = `${root}/${payload.server_id}/${payload.trip_id}`
        const finalPath = `${tripDirectory}/${key}`
        const stagingPath = `${tripDirectory}/.${key}.tmp-${newStageId()}`
        const proposedRecord: StoredSnapshotRecord = {
          storage_schema_version: 1,
          saved_at: new Date().toISOString(),
          wire: validWire
        }
        const serialized = JSON.stringify(proposedRecord)

        assertCommitCurrent(context)
        try {
          await ensureDirectory(tripDirectory)
          // Filesystem 8.1.4 may delete an existing destination before rename. The
          // module-level queue serializes all store instances; re-check only after it.
          const existing = await readExisting(finalPath, payload.server_id, payload.trip_id, readRecord)
          if (existing) {
            verifySameWire(existing.record, validWire)
            assertCommitCurrent(context)
            return existing.record
          }

          assertCommitCurrent(context)
          await filesystem.writeFile({
            path: stagingPath,
            directory,
            data: serialized,
            encoding: Encoding.UTF8,
            recursive: true
          })
          const staged = await readRecord(stagingPath, payload.server_id, payload.trip_id)
          verifySameWire(staged.record, validWire)

          // The final name is immutable and is never replaced. Staging remains invisible to scans.
          assertCommitCurrent(context)
          try {
            await filesystem.rename({ from: stagingPath, to: finalPath, directory, toDirectory: directory })
          } catch (error) {
            const racedExisting = await readExisting(finalPath, payload.server_id, payload.trip_id, readRecord)
            if (!racedExisting) throw error
            verifySameWire(racedExisting.record, validWire)
            await cleanupStaging(filesystem, stagingPath, directory)
            assertCommitCurrent(context)
            return racedExisting.record
          }

          const committed = await readRecord(finalPath, payload.server_id, payload.trip_id)
          verifySameWire(committed.record, validWire)
          // A session change during rename may leave a valid copy, but only under the
          // source UUID captured before the request; report cancellation, never success.
          assertCommitCurrent(context)
          return committed.record
        } catch (error) {
          await cleanupStaging(filesystem, stagingPath, directory)
          if (error instanceof SnapshotStoreError) throw error
          throw writeFailed(error)
        }
      })
    },

    async exportAll(budget = createBackupExportBudget()): Promise<StoredSnapshotRecord[]> {
      const scan = await scanAll(true, budget)
      if (scan.invalidCount > 0) throw new SnapshotStoreError('invalid_snapshot', '发现损坏或未知的离线行程记录，无法安全导出完整备份')
      return scan.records.map(item => item.record).sort(compareStoredSnapshots)
    },

    async restoreRecord(input: StoredSnapshotRecord, permit: BackupRestorePermit): Promise<StoredSnapshotRecord> {
      let record: StoredSnapshotRecord
      let payload: SnapshotPayload
      try {
        const checked = assertStoredSnapshotRecord(input)
        record = checked.record
        payload = checked.payload
      } catch (error) { throw fromValidationError(error) }
      const targetKey = snapshotRestoreTargetKey(record)
      if (permit.target_key !== targetKey || !await permit.isCurrent()) throw new SnapshotStoreError('session_changed', '当前备份恢复目标未获允许')
      return withNativeCommitLock(async () => {
        const tripDirectory = `${root}/${payload.server_id}/${payload.trip_id}`
        const finalPath = `${tripDirectory}/${snapshotFileName(payload, record.wire.payload_sha256)}`
        const stagingPath = `${tripDirectory}/.${snapshotFileName(payload, record.wire.payload_sha256)}.import-${newStageId()}`
        await ensureDirectory(tripDirectory)
        const readTarget = async (): Promise<LoadedRecord | null> => {
          try { return await readRecord(finalPath, payload.server_id, payload.trip_id, true) }
          catch (error) {
            if (isNotFound(error)) return null
            if (!(error instanceof SnapshotStoreError) || error.code !== 'invalid_snapshot') throw error
            try {
              const unbound = await readRecordUnbound(finalPath)
              // A semantically valid record at this key is protected even if it belongs
              // to another source identity or version; it is never a repair candidate.
              return unbound
            } catch (unboundError) {
              if (!(unboundError instanceof SnapshotStoreError) || unboundError.code !== 'invalid_snapshot') throw unboundError
            }
            if (permit.target_key !== targetKey || !await permit.isCurrent()) throw error
            let stat: Awaited<ReturnType<FilesystemPlugin['stat']>>
            try { stat = await filesystem.stat({ path: finalPath, directory }) }
            catch (statError) { if (isNotFound(statError)) return null; throw storageUnavailable(statError) }
            if (stat.type !== 'file') throw new SnapshotStoreError('snapshot_conflict', '恢复目标不是本次可安全修复的行程文件')
            await filesystem.deleteFile({ path: finalPath, directory })
            return null
          }
        }
        const existing = await readTarget()
        if (existing) return requireSameStoredSnapshot(existing.record, record)
        try {
          await filesystem.writeFile({ path: stagingPath, directory, data: JSON.stringify(record), encoding: Encoding.UTF8, recursive: true })
          const staged = await readRecord(stagingPath, payload.server_id, payload.trip_id)
          requireSameStoredSnapshot(staged.record, record)
          const raced = await readTarget()
          if (raced) {
            await cleanupStaging(filesystem, stagingPath, directory)
            return requireSameStoredSnapshot(raced.record, record)
          }
          try { await filesystem.rename({ from: stagingPath, to: finalPath, directory, toDirectory: directory }) }
          catch (error) {
            const afterRename = await readTarget()
            if (afterRename) {
              await cleanupStaging(filesystem, stagingPath, directory)
              return requireSameStoredSnapshot(afterRename.record, record)
            }
            throw error
          }
          const committed = await readRecord(finalPath, payload.server_id, payload.trip_id)
          return requireSameStoredSnapshot(committed.record, record)
        } catch (error) {
          await cleanupStaging(filesystem, stagingPath, directory)
          if (error instanceof SnapshotStoreError) throw error
          throw writeFailed(error)
        }
      })
    }
  }
}

export function createIndexedDbSnapshotStore(options: { databaseName?: string } = {}): SnapshotStore {
  const databaseName = options.databaseName ?? SNAPSHOT_DATABASE_NAME
  let databasePromise: Promise<IDBDatabase> | null = null

  function openDatabase(): Promise<IDBDatabase> {
    if (databasePromise) return databasePromise
    const opening = new Promise<IDBDatabase>((resolve, reject) => {
      const request = indexedDB.open(databaseName, SNAPSHOT_DATABASE_VERSION)
      request.onupgradeneeded = () => {
        const database = request.result
        if (!database.objectStoreNames.contains(SNAPSHOT_OBJECT_STORE)) database.createObjectStore(SNAPSHOT_OBJECT_STORE)
      }
      request.onsuccess = () => resolve(request.result)
      request.onerror = () => reject(storageUnavailable(request.error))
      request.onblocked = () => reject(new SnapshotStoreError('storage_unavailable', '离线行程存储被其他页面占用'))
    })
    const cached = opening.catch(error => {
      databasePromise = null
      throw error
    })
    databasePromise = cached
    return cached
  }

  async function readAll(): Promise<Array<{ key: string; record: StoredSnapshotRecord }>> {
    const database = await openDatabase()
    return new Promise((resolve, reject) => {
      const transaction = database.transaction(SNAPSHOT_OBJECT_STORE, 'readonly')
      const request = transaction.objectStore(SNAPSHOT_OBJECT_STORE).openCursor()
      const records: Array<{ key: string; record: StoredSnapshotRecord }> = []
      request.onsuccess = () => {
        const cursor = request.result
        if (!cursor) return
        if (typeof cursor.key === 'string') records.push({ key: cursor.key, record: cursor.value as StoredSnapshotRecord })
        cursor.continue()
      }
      request.onerror = () => reject(storageUnavailable(request.error))
      transaction.oncomplete = () => resolve(records)
      transaction.onerror = () => reject(storageUnavailable(transaction.error))
      transaction.onabort = () => reject(storageUnavailable(transaction.error))
    })
  }

  async function readByKey(key: string, expected: ReturnType<typeof expectedIdentity>): Promise<LoadedRecord | null> {
    const database = await openDatabase()
    const value = await new Promise<unknown>((resolve, reject) => {
      const transaction = database.transaction(SNAPSHOT_OBJECT_STORE, 'readonly')
      const request = transaction.objectStore(SNAPSHOT_OBJECT_STORE).get(key)
      request.onsuccess = () => resolve(request.result)
      request.onerror = () => reject(storageUnavailable(request.error))
      transaction.onerror = () => reject(storageUnavailable(transaction.error))
      transaction.onabort = () => reject(storageUnavailable(transaction.error))
    })
    if (value === undefined) return null
    try {
      const validated = assertStoredSnapshotRecord(value, expected)
      return { record: validated.record, payload: validated.payload }
    } catch (error) {
      throw storeValidationError(error)
    }
  }

  return {
    async scan(): Promise<SnapshotScanResult> {
      const stored = await readAll()
      const records: LoadedRecord[] = []
      let invalidCount = 0
      for (const entry of stored) {
        try {
          const validated = assertStoredSnapshotRecord(entry.record)
          if (entry.key !== snapshotStorageKey(validated.payload, validated.record.wire.payload_sha256)) {
            invalidCount += 1
            continue
          }
          records.push({ record: validated.record, payload: validated.payload })
        } catch {
          invalidCount += 1
        }
      }
      return { trips: latestSummaries(records), invalid_count: invalidCount, file_count: stored.length }
    },

    async readTrip(serverId: string, tripId: string): Promise<SnapshotTripReadResult> {
      const normalizedServerId = requireUuid(serverId)
      const normalizedTripId = requireUuid(tripId)
      const stored = await readAll()
      const records: LoadedRecord[] = []
      let invalidCount = 0
      for (const entry of stored) {
        try {
          const validated = assertStoredSnapshotRecord(entry.record)
          if (entry.key !== snapshotStorageKey(validated.payload, validated.record.wire.payload_sha256)) {
            invalidCount += 1
            continue
          }
          records.push({ record: validated.record, payload: validated.payload })
        } catch {
          invalidCount += 1
        }
      }
      const current = latestRecord(records.filter(({ payload }) =>
        payload.server_id === normalizedServerId && payload.trip_id === normalizedTripId
      ))
      return {
        record: current?.record ?? null,
        payload: current?.payload ?? null,
        invalid_count: invalidCount,
        file_count: stored.length
      }
    },

    async save(wire: SnapshotWire, context: SnapshotCommitContext): Promise<StoredSnapshotRecord> {
      const identity = expectedIdentity(context)
      const { wire: validWire, payload } = validateWire(wire, identity)
      const key = snapshotStorageKey(payload, validWire.payload_sha256)
      const proposedRecord: StoredSnapshotRecord = {
        storage_schema_version: 1,
        saved_at: new Date().toISOString(),
        wire: validWire
      }
      assertCommitCurrent(context)
      const database = await openDatabase()

      const result = await new Promise<StoredSnapshotRecord>((resolve, reject) => {
        const transaction = database.transaction(SNAPSHOT_OBJECT_STORE, 'readwrite')
        const store = transaction.objectStore(SNAPSHOT_OBJECT_STORE)
        const request = store.get(key)
        let selected: StoredSnapshotRecord | null = null
        let failure: SnapshotStoreError | null = null
        request.onsuccess = () => {
          if (!context.isSessionCurrent()) {
            failure = sessionChanged()
            transaction.abort()
            return
          }
          if (request.result !== undefined) {
            try {
              const existing = assertStoredSnapshotRecord(request.result, identity)
              verifySameWire(existing.record, validWire)
              selected = existing.record
            } catch (error) {
              failure = error instanceof SnapshotStoreError ? error : storeValidationError(error)
              transaction.abort()
            }
            return
          }
          try {
            store.add(proposedRecord, key)
            selected = proposedRecord
          } catch (error) {
            failure = writeFailed(error)
            transaction.abort()
          }
        }
        request.onerror = () => {
          failure = storageUnavailable(request.error)
          transaction.abort()
        }
        transaction.oncomplete = () => {
          if (failure) reject(failure)
          else if (!context.isSessionCurrent()) reject(sessionChanged())
          else if (!selected) reject(new SnapshotStoreError('storage_write_failed', '离线行程未能提交'))
          else resolve(selected)
        }
        transaction.onerror = () => reject(failure || storageUnavailable(transaction.error))
        transaction.onabort = () => reject(failure || storageUnavailable(transaction.error))
      })

      // Read back in a new transaction; success UI is based on persisted bytes, not memory.
      const readBack = await readByKey(key, identity)
      if (!readBack) throw new SnapshotStoreError('storage_readback_failed', '保存后无法读回离线行程')
      verifySameWire(readBack.record, validWire)
      if (!context.isSessionCurrent()) throw sessionChanged()
      return readBack.record ?? result
    },

    async exportAll(budget = createBackupExportBudget()): Promise<StoredSnapshotRecord[]> {
      const database = await openDatabase()
      return new Promise((resolve, reject) => {
        let transaction: IDBTransaction
        try { transaction = database.transaction(SNAPSHOT_OBJECT_STORE, 'readonly') }
        catch (error) { reject(storageUnavailable(error)); return }
        const records: StoredSnapshotRecord[] = []
        let failure: Error | null = null
        const request = transaction.objectStore(SNAPSHOT_OBJECT_STORE).openCursor()
        request.onsuccess = () => {
          const cursor = request.result
          if (!cursor || failure) return
          try {
            if (typeof cursor.key !== 'string') throw new SnapshotStoreError('invalid_snapshot', '离线行程存储包含未知索引，无法完整导出')
            const checked = assertStoredSnapshotRecord(cursor.value)
            if (cursor.key !== snapshotStorageKey(checked.payload, checked.record.wire.payload_sha256)) {
              throw new SnapshotStoreError('invalid_snapshot', '离线行程索引与内容不匹配，无法安全导出完整备份')
            }
            chargeBackupRecord(budget, checked.record)
            records.push(checked.record)
            cursor.continue()
          } catch (error) {
            failure = error instanceof Error ? error : new SnapshotStoreError('invalid_snapshot', '离线行程无法安全导出')
            transaction.abort()
          }
        }
        request.onerror = () => { failure = storageUnavailable(request.error); transaction.abort() }
        transaction.oncomplete = () => resolve(records.sort(compareStoredSnapshots))
        transaction.onerror = () => reject(failure || storageUnavailable(transaction.error))
        transaction.onabort = () => reject(failure || storageUnavailable(transaction.error))
      })
    },

    async restoreRecord(input: StoredSnapshotRecord, permit: BackupRestorePermit): Promise<StoredSnapshotRecord> {
      let checked: ReturnType<typeof assertStoredSnapshotRecord>
      try { checked = assertStoredSnapshotRecord(input) }
      catch (error) { throw fromValidationError(error) }
      const targetKey = snapshotRestoreTargetKey(checked.record)
      if (permit.target_key !== targetKey || !await permit.isCurrent()) throw new SnapshotStoreError('session_changed', '当前备份恢复目标未获允许')
      const key = snapshotStorageKey(checked.payload, checked.record.wire.payload_sha256)
      const database = await openDatabase()
      await new Promise<void>((resolve, reject) => {
        let transaction: IDBTransaction
        try { transaction = database.transaction(SNAPSHOT_OBJECT_STORE, 'readwrite') }
        catch (error) { reject(storageUnavailable(error)); return }
        const store = transaction.objectStore(SNAPSHOT_OBJECT_STORE)
        const request = store.get(key)
        let failure: SnapshotStoreError | null = null
        request.onsuccess = () => {
          if (request.result !== undefined) {
            try { requireSameStoredSnapshot(assertStoredSnapshotRecord(request.result).record, checked.record) }
            catch (error) { failure = error instanceof SnapshotStoreError ? error : fromValidationError(error); transaction.abort() }
            return
          }
          try { store.add(checked.record, key) }
          catch (error) { failure = writeFailed(error); transaction.abort() }
        }
        request.onerror = () => { failure = storageUnavailable(request.error); transaction.abort() }
        transaction.oncomplete = () => resolve()
        transaction.onerror = () => reject(failure || storageUnavailable(transaction.error))
        transaction.onabort = () => reject(failure || storageUnavailable(transaction.error))
      })
      const readBack = await readByKey(key, {
        server_id: checked.payload.server_id,
        trip_id: checked.payload.trip_id,
        trip_version_id: checked.payload.trip_version_id,
        version_no: checked.payload.version_no,
        plan_hash: checked.payload.plan_hash
      })
      if (!readBack) throw new SnapshotStoreError('storage_readback_failed', '恢复后的行程没有读回')
      return requireSameStoredSnapshot(readBack.record, checked.record)
    }
  }
}

function expectedIdentity(context: SnapshotCommitContext) {
  return {
    server_id: requireUuid(context.server_id),
    trip_id: requireUuid(context.expected.trip_id),
    trip_version_id: requireUuid(context.expected.trip_version_id),
    version_no: context.expected.version_no,
    plan_hash: context.expected.plan_hash
  }
}

function validateWire(wire: SnapshotWire, expected: ReturnType<typeof expectedIdentity>) {
  try { return assertSnapshotWire(wire, expected) }
  catch (error) { throw storeValidationError(error) }
}

function verifySameWire(record: StoredSnapshotRecord, wire: SnapshotWire): void {
  if (record.wire.payload_sha256 !== wire.payload_sha256 || record.wire.payload_json !== wire.payload_json) {
    throw new SnapshotStoreError('snapshot_conflict', '同一行程版本的本地快照内容不一致，原文件已保留')
  }
}

function compareStoredSnapshots(left: StoredSnapshotRecord, right: StoredSnapshotRecord): number {
  const a = assertStoredSnapshotRecord(left).payload
  const b = assertStoredSnapshotRecord(right).payload
  return `${a.server_id}/${a.trip_id}/${a.version_no}/${a.trip_version_id}/${left.wire.payload_sha256}`
    .localeCompare(`${b.server_id}/${b.trip_id}/${b.version_no}/${b.trip_version_id}/${right.wire.payload_sha256}`)
}

function requireSameStoredSnapshot(left: StoredSnapshotRecord, right: StoredSnapshotRecord): StoredSnapshotRecord {
  if (left.storage_schema_version !== right.storage_schema_version || left.saved_at !== right.saved_at ||
      left.wire.schema_version !== right.wire.schema_version || left.wire.payload_json !== right.wire.payload_json ||
      left.wire.payload_sha256 !== right.wire.payload_sha256) {
    throw new SnapshotStoreError('snapshot_conflict', '已有离线行程与待恢复记录不同，未覆盖原内容')
  }
  return left
}

function latestSummaries(records: LoadedRecord[]): SavedTripSummary[] {
  const current = new Map<string, LoadedRecord>()
  for (const item of records) {
    const key = `${item.payload.server_id}/${item.payload.trip_id}`
    const previous = current.get(key)
    if (!previous || isNewer(item, previous)) current.set(key, item)
  }
  return [...current.values()].map(({ record, payload }) => ({
    server_id: payload.server_id,
    trip_id: payload.trip_id,
    trip_version_id: payload.trip_version_id,
    version_no: payload.version_no,
    plan_hash: payload.plan_hash,
    payload_sha256: record.wire.payload_sha256,
    city: payload.plan.city,
    start_date: payload.plan.start_date,
    end_date: payload.plan.end_date,
    saved_at: record.saved_at
  })).sort((left, right) => Date.parse(right.saved_at) - Date.parse(left.saved_at))
}

function latestRecord(records: LoadedRecord[]): LoadedRecord | null {
  if (records.length === 0) return null
  return records.reduce((best, candidate) => isNewer(candidate, best) ? candidate : best)
}

function isNewer(candidate: LoadedRecord, previous: LoadedRecord): boolean {
  if (candidate.payload.version_no !== previous.payload.version_no) return candidate.payload.version_no > previous.payload.version_no
  const savedDiff = Date.parse(candidate.record.saved_at) - Date.parse(previous.record.saved_at)
  if (savedDiff !== 0) return savedDiff > 0
  return candidate.record.wire.payload_sha256 > previous.record.wire.payload_sha256
}

function snapshotFileName(payload: SnapshotPayload, payloadSha256: string): string {
  return `v${payload.version_no}-${payload.trip_version_id}-${payloadSha256}.json`
}

function snapshotStorageKey(payload: SnapshotPayload, payloadSha256: string): string {
  return `${payload.server_id}/${payload.trip_id}/${payload.trip_version_id}/${payloadSha256}`
}

function isFinalSnapshotName(name: string): boolean {
  return /^v[1-9]\d*-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}-[0-9a-f]{64}\.json$/i.test(name)
}

function newStageId(): string {
  const bytes = new Uint8Array(8)
  try { globalThis.crypto.getRandomValues(bytes) }
  catch { /* Date/counter fallback is unique enough for non-secret staging names. */ }
  const random = [...bytes].map(byte => byte.toString(16).padStart(2, '0')).join('')
  return `${Date.now().toString(36)}-${++stageCounter}-${random}`
}

let stageCounter = 0

async function readExisting(
  path: string,
  serverId: string,
  tripId: string,
  readRecord: (path: string, serverId: string, tripId: string) => Promise<LoadedRecord>
): Promise<LoadedRecord | null> {
  try { return await readRecord(path, serverId, tripId) }
  catch (error) {
    if (isNotFound(error)) return null
    throw error
  }
}

async function cleanupStaging(filesystem: FilesystemPlugin, path: string, directory: Directory): Promise<void> {
  try { await filesystem.deleteFile({ path, directory }) }
  catch { /* Only our unique staging file is targeted; keep the original failure. */ }
}

function assertCommitCurrent(context: SnapshotCommitContext): void {
  if (!context.isSessionCurrent()) throw sessionChanged()
}

function withNativeCommitLock<T>(operation: () => Promise<T>): Promise<T> {
  const queued = nativeCommitQueue.then(operation)
  nativeCommitQueue = queued.then(() => undefined, () => undefined)
  return queued
}

function sessionChanged(): SnapshotStoreError {
  return new SnapshotStoreError('session_changed', '电脑连接已变化；本次下载未标记为已保存')
}

function requireUuid(value: string): string {
  const normalized = normalizeSnapshotUuid(value)
  if (!normalized) throw new SnapshotStoreError('invalid_snapshot', '行程来源标识无效')
  return normalized
}

function fromValidationError(error: unknown): SnapshotStoreError {
  if (error instanceof SnapshotStoreError) return error
  if (error instanceof SnapshotValidationError) return new SnapshotStoreError('invalid_snapshot', error.message)
  return new SnapshotStoreError('invalid_snapshot', '离线行程校验失败')
}

function assertSnapshotJsonWithoutDuplicates(source: string, message: string): void {
  try { assertNoDuplicateJsonKeys(source) }
  catch (error) {
    if (error instanceof BackupValidationError && error.code === 'duplicate_key') {
      throw new SnapshotStoreError('invalid_snapshot', message)
    }
    throw error
  }
}

function storeValidationError(error: unknown): SnapshotStoreError {
  return fromValidationError(error)
}

function isNotFound(error: unknown): boolean {
  if (!error || typeof error !== 'object') return false
  const value = error as { code?: unknown; message?: unknown }
  return value.code === 'OS-PLUG-FILE-0008' ||
    (typeof value.message === 'string' && /not found|does not exist|no such file/i.test(value.message))
}

function storageUnavailable(error: unknown): SnapshotStoreError {
  if (error instanceof SnapshotStoreError) return error
  return new SnapshotStoreError('storage_unavailable', '设备离线行程存储暂时无法访问')
}

function writeFailed(error: unknown): SnapshotStoreError {
  if (error instanceof SnapshotStoreError) return error
  return new SnapshotStoreError('storage_write_failed', '设备未能保存离线行程；原有版本保持不变')
}
