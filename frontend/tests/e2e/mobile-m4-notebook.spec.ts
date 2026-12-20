import { expect, test } from '@playwright/test'
import type { SnapshotPayload } from '../../src/mobile/snapshot-types'

const serverId = 'a7f19ff0-e5d0-4492-8f75-5afe812cb0b3'
const tripId = 'b7f19ff0-e5d0-4492-8f75-5afe812cb0b3'
const versionId = 'c7f19ff0-e5d0-4492-8f75-5afe812cb0b3'
const planHash = 'a'.repeat(64)
const now = '2026-10-16T12:00:00Z'

function makeSnapshot(): SnapshotPayload {
  return {
    schema_version: 1,
    server_id: serverId,
    trip_id: tripId,
    trip_version_id: versionId,
    version_no: 1,
    plan_hash: planHash,
    trip_created_at: now,
    exported_at: now,
    plan: {
      city: '杭州',
      start_date: '2026-10-20',
      end_date: '2026-10-20',
      days: [],
      weather_info: [],
      overall_suggestions: '按保存时的安排出行'
    },
    hotel_selection: null,
    readiness: {
      state: 'ready',
      run_id: 'readiness-run-1',
      trip_version_id: versionId,
      plan_hash: planHash,
      captured_at: now,
      items: []
    },
    tickets: { state: 'absent', run_id: null, trip_version_id: null, plan_hash: null, captured_at: null, items: [] }
  } as SnapshotPayload
}

test('M4 IndexedDB exports every Notebook revision and receipt, then appends byte-exactly', async ({ page }) => {
  const snapshot = makeSnapshot()
  await page.route('**/api/**', route => route.abort())
  await page.goto('/mobile')

  const result = await page.evaluate(async snapshotValue => {
    const storeModule = await import(`${window.location.origin}/src/mobile/notebook-store.ts`)
    const validation = await import(`${window.location.origin}/src/mobile/notebook-validation.ts`)
    const backupValidation = await import(`${window.location.origin}/src/mobile/backup-validation.ts`)
    const permit = (targetKey: string, isCurrent: () => Promise<boolean> = async () => true) => ({
      backup_id: 'a87f19ff-e5d0-4492-8f75-5afe812cb0b3',
      payload_sha256: 'c'.repeat(64),
      target_key: targetKey,
      isCurrent
    })
    const permitForRevision = (record: { wire: { payload_sha256: string }; [key: string]: unknown }, isCurrent?: () => Promise<boolean>) =>
      permit(backupValidation.notebookRevisionRestoreTargetKey(record as never), isCurrent)
    const permitForReceipt = (record: { receipt: unknown }, isCurrent?: () => Promise<boolean>) =>
      permit(backupValidation.notebookReceiptRestoreTargetKey(record as never), isCurrent)
    const source = storeModule.createIndexedDbNotebookStore({ databaseName: `m4-notebook-source-${crypto.randomUUID()}` })
    const expected = await (async () => {
      const rev1Notebook = {
        schema_version: 1 as const, notebook_id: 'd7f19ff0-e5d0-4492-8f75-5afe812cb0b3', server_id: snapshotValue.server_id,
        trip_id: snapshotValue.trip_id, revision: 1, updated_at: '2026-10-16T12:00:00Z', entries: [{
          id: 'e7f19ff0-e5d0-4492-8f75-5afe812cb0b3', kind: 'note' as const, text: '保留原始备注', completed: false, deleted: false,
          revision: 1, created_at: '2026-10-16T12:00:00Z', updated_at: '2026-10-16T12:00:00Z',
          source_trip_version_id: snapshotValue.trip_version_id, source_plan_hash: snapshotValue.plan_hash,
          anchor: { kind: 'trip' as const, target_id: snapshotValue.trip_id, label: '整个行程' }
        }]
      }
      const rev1 = await source.mutate(snapshotValue, 0, () => rev1Notebook)
      const rev2Notebook = { ...rev1Notebook, revision: 2, updated_at: '2026-10-16T12:01:00Z', entries: [
        rev1Notebook.entries[0]!,
        { ...rev1Notebook.entries[0]!, id: 'f7f19ff0-e5d0-4492-8f75-5afe812cb0b3', kind: 'todo' as const,
          text: '离线待办', completed: false, deleted: false, revision: 2, created_at: '2026-10-16T12:01:00Z', updated_at: '2026-10-16T12:01:00Z' }
      ] }
      const rev2 = await source.mutate(snapshotValue, 1, () => rev2Notebook)
      const rev3Notebook = { ...rev2Notebook, revision: 3, updated_at: '2026-10-16T12:02:00Z', entries: [
        { ...rev2Notebook.entries[0]!, deleted: true, revision: 3, updated_at: '2026-10-16T12:02:00Z' },
        { ...rev2Notebook.entries[1]!, completed: true, revision: 3, updated_at: '2026-10-16T12:02:00Z' }
      ] }
      const rev3 = await source.mutate(snapshotValue, 2, () => rev3Notebook)
      const receipt1 = { schema_version: 1 as const, receipt_id: '187a7e4e-08fd-4b56-bbc6-74f55c857200',
        server_id: snapshotValue.server_id, trip_id: snapshotValue.trip_id, notebook_id: rev1Notebook.notebook_id,
        revision: 1, payload_sha256: rev1.record!.wire.payload_sha256, received_at: '2026-10-16T12:03:00Z', status: 'stored' as const }
      const receipt3 = { schema_version: 1 as const, receipt_id: '287a7e4e-08fd-4b56-bbc6-74f55c857200',
        server_id: snapshotValue.server_id, trip_id: snapshotValue.trip_id, notebook_id: rev1Notebook.notebook_id,
        revision: 3, payload_sha256: rev3.record!.wire.payload_sha256, received_at: '2026-10-16T12:04:00Z', status: 'stored' as const }
      await source.saveReceipt(snapshotValue, receipt1)
      await source.saveReceipt(snapshotValue, receipt3)
      return {
        revisions: [rev1.record!, rev2.record!, rev3.record!],
        receipts: [{ storage_schema_version: 1 as const, receipt: receipt1 }, { storage_schema_version: 1 as const, receipt: receipt3 }]
      }
    })()

    const budget = { serialized_record_bytes: 0, item_count: 0, original_image_bytes: 0 }
    const exported = await source.exportAll(budget)
    const expectedBytes = [...expected.revisions, ...expected.receipts]
      .reduce((sum, record) => sum + new TextEncoder().encode(JSON.stringify(record)).byteLength, 0)
    const budgetErrorCode = await source.exportAll({ serialized_record_bytes: 64 * 1024 * 1024, item_count: 0, original_image_bytes: 0 })
      .then(() => null, (error: { code?: string; name?: string }) => error.code || error.name || 'unknown-error')

    const target = storeModule.createIndexedDbNotebookStore({ databaseName: `m4-notebook-target-${crypto.randomUUID()}` })
    const orphanReceiptRejected = await target.restoreReceipt(exported.receipts[0]!, permitForReceipt(exported.receipts[0]!))
      .then(() => false, (error: { code?: string }) => error.code === 'receipt_conflict')
    const denied = storeModule.createIndexedDbNotebookStore({ databaseName: `m4-notebook-denied-${crypto.randomUUID()}` })
    const deniedResult = await denied.restoreRevision(exported.revisions[0]!, permitForRevision(exported.revisions[0]!, async () => false))
      .then(() => 'unexpected-success', (error: { code?: string }) => error.code || 'unknown-error')
    for (const record of exported.revisions) await target.restoreRevision(record, permitForRevision(record))
    await target.restoreRevision(exported.revisions[0]!, permitForRevision(exported.revisions[0]!))
    for (const record of exported.receipts) await target.restoreReceipt(record, permitForReceipt(record))
    await target.restoreReceipt(exported.receipts[0]!, permitForReceipt(exported.receipts[0]!))
    const restored = await target.exportAll()

    const changed = JSON.parse(exported.revisions[0]!.wire.payload_json) as { entries: Array<{ text: string }> }
    changed.entries[0]!.text = '不同内容，不得覆盖'
    const changedJson = JSON.stringify(changed)
    const changedRecord = {
      ...exported.revisions[0]!,
      wire: { ...exported.revisions[0]!.wire, payload_json: changedJson, payload_sha256: validation.notebookPayloadSha256(changedJson) }
    }
    const conflictRejected = await target.restoreRevision(changedRecord, permitForRevision(exported.revisions[0]!))
      .then(() => false, (error: { code?: string }) => error.code === 'notebook_conflict' || error.code === 'invalid_notebook')
    const incomplete = storeModule.createIndexedDbNotebookStore({ databaseName: `m4-notebook-gap-${crypto.randomUUID()}` })
    await incomplete.restoreRevision(exported.revisions[1]!, permitForRevision(exported.revisions[1]!))
    const gapRejected = await incomplete.exportAll().then(() => false, (error: { code?: string }) => error.code === 'invalid_notebook')

    const unknownDatabaseName = `m4-notebook-key-${crypto.randomUUID()}`
    const unknown = storeModule.createIndexedDbNotebookStore({ databaseName: unknownDatabaseName })
    await unknown.exportAll()
    const database = await new Promise<IDBDatabase>((resolve, reject) => {
      const request = indexedDB.open(unknownDatabaseName)
      request.onsuccess = () => resolve(request.result)
      request.onerror = () => reject(request.error)
    })
    await new Promise<void>((resolve, reject) => {
      const transaction = database.transaction('notebooks', 'readwrite')
      transaction.objectStore('notebooks').add(expected.revisions[0]!, 'malformed-index')
      transaction.oncomplete = () => resolve()
      transaction.onerror = () => reject(transaction.error)
      transaction.onabort = () => reject(transaction.error)
    })
    const unknownKeyRejected = await unknown.exportAll()
      .then(() => false, (error: { code?: string }) => error.code === 'invalid_notebook')
    database.close()

    return {
      exported,
      expected,
      restored,
      budget,
      expectedBytes,
      budgetErrorCode,
      orphanReceiptRejected,
      deniedResult,
      conflictRejected,
      gapRejected,
      unknownKeyRejected
    }
  }, snapshot)

  expect(result.exported).toEqual(result.expected)
  expect(result.restored).toEqual(result.expected)
  expect(result.budget.item_count).toBe(5)
  expect(result.budget.serialized_record_bytes).toBe(result.expectedBytes)
  expect(result.budgetErrorCode).toBe('file_too_large')
  expect(result.orphanReceiptRejected).toBe(true)
  expect(result.deniedResult).toBe('restore_not_allowed')
  expect(result.conflictRejected).toBe(true)
  expect(result.gapRejected).toBe(true)
  expect(result.unknownKeyRejected).toBe(true)
})

test('M4 native Filesystem enumerates old revisions, restores original saved_at, and rejects unknown rows', async ({ page }) => {
  const snapshot = makeSnapshot()
  await page.route('**/api/**', route => route.abort())
  await page.goto('/mobile')

  const result = await page.evaluate(async snapshotValue => {
    const module = await import(`${window.location.origin}/src/mobile/notebook-store.ts`)
    const validation = await import(`${window.location.origin}/src/mobile/notebook-validation.ts`)
    const backupValidation = await import(`${window.location.origin}/src/mobile/backup-validation.ts`)
    const createFilesystem = () => {
      const files = new Map<string, string>()
      const directories = new Set<string>(['DATA'])
      const fullPath = (directory: string, path: string) => `${directory}/${path.replace(/^\/+/, '')}`
      const notFound = () => Object.assign(new Error('No such file or directory'), { code: 'OS-PLUG-FILE-0008' })
      const ensureParents = (path: string) => {
        const parts = path.split('/')
        let current = parts[0] || 'DATA'
        directories.add(current)
        for (const part of parts.slice(1, -1)) { current += `/${part}`; directories.add(current) }
      }
      const filesystem = {
        async stat(options: { path: string; directory: string }) {
          const key = fullPath(options.directory, options.path)
          const value = files.get(key)
          if (value !== undefined) return { name: key.split('/').pop()!, type: 'file', size: new TextEncoder().encode(value).byteLength, uri: `file://${key}` }
          if (directories.has(key)) return { name: key.split('/').pop()!, type: 'directory', size: 0, uri: `file://${key}` }
          throw notFound()
        },
        async mkdir(options: { path: string; directory: string }) {
          const key = fullPath(options.directory, options.path)
          const parts = key.split('/')
          let current = parts[0]!
          directories.add(current)
          for (const part of parts.slice(1)) { current += `/${part}`; directories.add(current) }
        },
        async readdir(options: { path: string; directory: string }) {
          const parent = fullPath(options.directory, options.path)
          if (!directories.has(parent)) throw notFound()
          const prefix = `${parent}/`
          const children = new Map<string, 'file' | 'directory'>()
          for (const child of directories) {
            if (!child.startsWith(prefix)) continue
            const rest = child.slice(prefix.length)
            if (rest && !rest.includes('/')) children.set(rest, 'directory')
          }
          for (const child of files.keys()) {
            if (!child.startsWith(prefix)) continue
            const rest = child.slice(prefix.length)
            if (rest && !rest.includes('/')) children.set(rest, 'file')
          }
          return { files: [...children].map(([name, type]) => ({ name, type, size: 0, uri: `file://${prefix}${name}` })) }
        },
        async writeFile(options: { path: string; directory: string; data: string }) {
          const key = fullPath(options.directory, options.path)
          ensureParents(key)
          files.set(key, options.data)
          return { uri: `file://${key}` }
        },
        async readFile(options: { path: string; directory: string }) {
          const key = fullPath(options.directory, options.path)
          const value = files.get(key)
          if (value === undefined) throw notFound()
          return { data: value }
        },
        async rename(options: { from: string; to: string; directory: string; toDirectory?: string }) {
          const from = fullPath(options.directory, options.from)
          const to = fullPath(options.toDirectory || options.directory, options.to)
          const value = files.get(from)
          if (value === undefined) throw notFound()
          if (files.has(to)) throw new Error('fake Filesystem refuses overwrite')
          ensureParents(to)
          files.set(to, value)
          files.delete(from)
        },
        async deleteFile(options: { path: string; directory: string }) { files.delete(fullPath(options.directory, options.path)) },
        addFile(path: string, contents: string) { ensureParents(path); files.set(path, contents) },
        addUnknownFile(path: string) { ensureParents(path); files.set(path, '{"unexpected":true}') }
      }
      return { filesystem, files }
    }
    const makeNotebook = (revision: number, entries: Array<Record<string, unknown>>, updatedAt: string) => ({
      schema_version: 1 as const,
      notebook_id: 'd7f19ff0-e5d0-4492-8f75-5afe812cb0b3',
      server_id: snapshotValue.server_id,
      trip_id: snapshotValue.trip_id,
      revision,
      updated_at: updatedAt,
      entries
    })
    const entry1 = {
      id: 'e7f19ff0-e5d0-4492-8f75-5afe812cb0b3', kind: 'note', text: '本地全历史', completed: false, deleted: false,
      revision: 1, created_at: '2026-10-16T12:00:00Z', updated_at: '2026-10-16T12:00:00Z',
      source_trip_version_id: snapshotValue.trip_version_id, source_plan_hash: snapshotValue.plan_hash,
      anchor: { kind: 'trip', target_id: snapshotValue.trip_id, label: '整个行程' }
    }
    const rev1 = makeNotebook(1, [entry1], '2026-10-16T12:00:00Z')
    const rev2 = makeNotebook(2, [{ ...entry1, deleted: true, revision: 2, updated_at: '2026-10-16T12:01:00Z' }], '2026-10-16T12:01:00Z')
    const sourceFs = createFilesystem()
    const source = module.createFilesystemNotebookStore(sourceFs.filesystem)
    const state1 = await source.mutate(snapshotValue, 0, () => rev1)
    const state2 = await source.mutate(snapshotValue, 1, () => rev2)
    const receipt = {
      schema_version: 1,
      receipt_id: '187a7e4e-08fd-4b56-bbc6-74f55c857200',
      server_id: snapshotValue.server_id,
      trip_id: snapshotValue.trip_id,
      notebook_id: rev1.notebook_id,
      revision: 1,
      payload_sha256: state1.record!.wire.payload_sha256,
      received_at: '2026-10-16T12:03:00Z',
      status: 'stored'
    }
    await source.saveReceipt(snapshotValue, receipt)
    const expected = await source.exportAll()

    const targetFs = createFilesystem()
    const target = module.createFilesystemNotebookStore(targetFs.filesystem)
    const permit = (targetKey: string, isCurrent: () => Promise<boolean> = async () => true) => ({
      backup_id: 'a87f19ff-e5d0-4492-8f75-5afe812cb0b3',
      payload_sha256: 'c'.repeat(64),
      target_key: targetKey,
      isCurrent
    })
    const permitForRevision = (record: { wire: { payload_sha256: string }; [key: string]: unknown }, isCurrent?: () => Promise<boolean>) =>
      permit(backupValidation.notebookRevisionRestoreTargetKey(record as never), isCurrent)
    const permitForReceipt = (record: { receipt: unknown }, isCurrent?: () => Promise<boolean>) =>
      permit(backupValidation.notebookReceiptRestoreTargetKey(record as never), isCurrent)
    const orphanRejected = await target.restoreReceipt(expected.receipts[0]!, permitForReceipt(expected.receipts[0]!))
      .then(() => false, (error: { code?: string }) => error.code === 'receipt_conflict')
    for (const revision of expected.revisions) await target.restoreRevision(revision, permitForRevision(revision))
    await target.restoreRevision(expected.revisions[0]!, permitForRevision(expected.revisions[0]!))
    for (const value of expected.receipts) await target.restoreReceipt(value, permitForReceipt(value))
    const restored = await target.exportAll()

    const changed = JSON.parse(expected.revisions[0]!.wire.payload_json) as { entries: Array<{ text: string }> }
    changed.entries[0]!.text = '不同文字'
    const changedJson = JSON.stringify(changed)
    const changedRecord = { ...expected.revisions[0]!, wire: {
      ...expected.revisions[0]!.wire, payload_json: changedJson, payload_sha256: validation.notebookPayloadSha256(changedJson)
    } }
    const conflictRejected = await target.restoreRevision(changedRecord, permitForRevision(expected.revisions[0]!))
      .then(() => false, (error: { code?: string }) => error.code === 'notebook_conflict' || error.code === 'invalid_notebook')
    const savedAtPreserved = restored.revisions[0]!.saved_at === state1.record!.saved_at &&
      restored.revisions[1]!.saved_at === state2.record!.saved_at

    const targetFilePath = `DATA/trip-planner/mobile-notebooks/v1/${snapshotValue.server_id}/${snapshotValue.trip_id}/n1-${expected.revisions[0]!.wire.payload_sha256}.json`
    const protectedFs = createFilesystem()
    const protectedStore = module.createFilesystemNotebookStore(protectedFs.filesystem)
    const differentContents = JSON.stringify(changedRecord)
    protectedFs.filesystem.addFile(targetFilePath, differentContents)
    const protectedConflict = await protectedStore.restoreRevision(expected.revisions[0]!, permitForRevision(expected.revisions[0]!))
      .then(() => false, (error: { code?: string }) => error.code === 'notebook_conflict')
    const preservedDifferentRecord = protectedFs.files.get(targetFilePath) === differentContents

    const halfWriteFs = createFilesystem()
    const halfWriteStore = module.createFilesystemNotebookStore(halfWriteFs.filesystem)
    halfWriteFs.filesystem.addFile(targetFilePath, '{"storage_schema_version":1,"saved_at":')
    await halfWriteStore.restoreRevision(expected.revisions[0]!, permitForRevision(expected.revisions[0]!))
    const halfWriteRestored = await halfWriteStore.exportAll()

    const futureSchemaFs = createFilesystem()
    const futureSchemaStore = module.createFilesystemNotebookStore(futureSchemaFs.filesystem)
    const futureSchemaContents = JSON.stringify({ storage_schema_version: 2, saved_at: '2026-10-16T12:00:00Z', wire: expected.revisions[0]!.wire })
    futureSchemaFs.filesystem.addFile(targetFilePath, futureSchemaContents)
    const futureSchemaRejected = await futureSchemaStore.restoreRevision(expected.revisions[0]!, permitForRevision(expected.revisions[0]!))
      .then(() => false, (error: { code?: string }) => error.code === 'unsupported_schema')
    const futureSchemaPreserved = futureSchemaFs.files.get(targetFilePath) === futureSchemaContents

    const incompleteFs = createFilesystem()
    const incomplete = module.createFilesystemNotebookStore(incompleteFs.filesystem)
    await incomplete.restoreRevision(expected.revisions[1]!, permitForRevision(expected.revisions[1]!))
    const gapRejected = await incomplete.exportAll().then(() => false, (error: { code?: string }) => error.code === 'invalid_notebook')

    const corruptFs = createFilesystem()
    const corrupt = module.createFilesystemNotebookStore(corruptFs.filesystem)
    await corrupt.restoreRevision(expected.revisions[0]!, permitForRevision(expected.revisions[0]!))
    corruptFs.filesystem.addUnknownFile(`DATA/trip-planner/mobile-notebooks/v1/${snapshotValue.server_id}/${snapshotValue.trip_id}/unexpected.json`)
    const unknownRejected = await corrupt.exportAll().then(() => false, (error: { code?: string }) => error.code === 'invalid_notebook')
    const deniedFs = createFilesystem()
    const deniedStore = module.createFilesystemNotebookStore(deniedFs.filesystem)
    const deniedContents = '{"storage_schema_version":1,"saved_at":'
    deniedFs.filesystem.addFile(targetFilePath, deniedContents)
    const deniedRepair = await deniedStore.restoreRevision(expected.revisions[0]!, permitForRevision(expected.revisions[0]!, async () => false))
      .then(() => false, (error: { code?: string }) => error.code === 'restore_not_allowed')
    const deniedTargetPreserved = deniedFs.files.get(targetFilePath) === deniedContents

    const receiptPath = `DATA/trip-planner/mobile-notebooks/v1/${snapshotValue.server_id}/${snapshotValue.trip_id}/r${expected.receipts[0]!.receipt.revision}-${expected.receipts[0]!.receipt.payload_sha256}.json`
    const halfReceiptFs = createFilesystem()
    const halfReceiptStore = module.createFilesystemNotebookStore(halfReceiptFs.filesystem)
    await halfReceiptStore.restoreRevision(expected.revisions[0]!, permitForRevision(expected.revisions[0]!))
    halfReceiptFs.filesystem.addFile(receiptPath, '{"storage_schema_version":1,"receipt":')
    await halfReceiptStore.restoreReceipt(expected.receipts[0]!, permitForReceipt(expected.receipts[0]!))
    const halfReceiptRestored = await halfReceiptStore.exportAll()

    return {
      expected, restored, orphanRejected, conflictRejected, savedAtPreserved, protectedConflict,
      preservedDifferentRecord, halfWriteRestored, futureSchemaRejected, futureSchemaPreserved,
      deniedRepair, deniedTargetPreserved, halfReceiptRestored, gapRejected, unknownRejected
    }
  }, snapshot)

  expect(result.restored).toEqual(result.expected)
  expect(result.orphanRejected).toBe(true)
  expect(result.conflictRejected).toBe(true)
  expect(result.savedAtPreserved).toBe(true)
  expect(result.protectedConflict).toBe(true)
  expect(result.preservedDifferentRecord).toBe(true)
  expect(result.halfWriteRestored.revisions).toHaveLength(1)
  expect(result.halfWriteRestored.revisions[0]).toEqual(result.expected.revisions[0])
  expect(result.futureSchemaRejected).toBe(true)
  expect(result.futureSchemaPreserved).toBe(true)
  expect(result.deniedRepair).toBe(true)
  expect(result.deniedTargetPreserved).toBe(true)
  expect(result.halfReceiptRestored.receipts).toEqual(result.expected.receipts)
  expect(result.gapRejected).toBe(true)
  expect(result.unknownRejected).toBe(true)
})
