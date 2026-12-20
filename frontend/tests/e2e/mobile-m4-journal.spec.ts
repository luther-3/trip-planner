import { expect, test, type Page } from '@playwright/test'

const APP_ORIGIN = process.env.E2E_BASE_URL || 'http://127.0.0.1:5182'

test('M4 IndexedDB journal survives a new store instance and gates receipts behind verified completion', async ({ page }) => {
  await page.goto(`${APP_ORIGIN}/mobile`)
  const result = await page.evaluate(async () => {
    const { createIndexedDbBackupStore } = await import('/src/mobile/backup-store.ts')
    const databaseName = 'trip-planner.mobile.backups.journal-test.v1'
    const firstStore = createIndexedDbBackupStore({ databaseName })
    const backupId = 'a7f19ff0-e5d0-4492-8f75-5afe812cb0b3'
    const payloadSha = 'b'.repeat(64)
    const bytes = new TextEncoder().encode('{"journal":"fixture"}')
    const fileDigest = await crypto.subtle.digest('SHA-256', bytes)
    const fileSha = Array.from(new Uint8Array(fileDigest), value => value.toString(16).padStart(2, '0')).join('')
    const stagedName = `${backupId}-${fileSha}.json`
    const initialTime = new Date(Date.now() - 60_000).toISOString()
    const stageInput = { backup_id: backupId, payload_sha256: payloadSha, file_sha256: fileSha, file_size: bytes.byteLength, bytes }
    await firstStore.stageImport(stageInput)
    const pending = await firstStore.beginPending({
      schema_version: 1,
      backup_id: backupId,
      payload_sha256: payloadSha,
      file_sha256: fileSha,
      file_size: bytes.byteLength,
      staged_file_name: stagedName,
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
      created_at: initialTime,
      updated_at: initialTime
    })

    const mutateStoredStage = async (update: (record: Record<string, unknown>) => void) => {
      const database = await new Promise<IDBDatabase>((resolve, reject) => {
        const opening = indexedDB.open(databaseName)
        opening.onsuccess = () => resolve(opening.result)
        opening.onerror = () => reject(opening.error)
      })
      try {
        await new Promise<void>((resolve, reject) => {
          const transaction = database.transaction('staged', 'readwrite')
          const request = transaction.objectStore('staged').get(stagedName)
          request.onsuccess = () => {
            if (!request.result) { transaction.abort(); reject(new Error('Missing staged package row')); return }
            const row = request.result as Record<string, unknown>
            update(row)
            transaction.objectStore('staged').put(row)
          }
          request.onerror = () => reject(request.error)
          transaction.oncomplete = () => resolve()
          transaction.onerror = () => reject(transaction.error)
          transaction.onabort = () => reject(transaction.error || new Error('Stage metadata transaction aborted'))
        })
      } finally { database.close() }
    }
    await mutateStoredStage(row => { row.bytes = new Blob([new TextEncoder().encode('truncated-stage-fixture')]) })
    await firstStore.stageImport(stageInput)
    const repairedStageBytes = await firstStore.readStagedImport({ file_name: stagedName, file_sha256: fileSha, file_size: bytes.byteLength })
    const indexedDbStageRepairMatches = repairedStageBytes.byteLength === bytes.byteLength &&
      Array.from(repairedStageBytes).every((value, index) => value === bytes[index])
    repairedStageBytes.fill(0)

    let differentMetadataRejected = false
    try { await firstStore.stageImport({ ...stageInput, payload_sha256: 'c'.repeat(64) }) }
    catch (error) { differentMetadataRejected = (error as { code?: unknown }).code === 'backup_conflict' }
    const stageAfterDifferentMetadata = await firstStore.readStagedImport({ file_name: stagedName, file_sha256: fileSha, file_size: bytes.byteLength })
    const differentMetadataLeftOriginal = stageAfterDifferentMetadata.byteLength === bytes.byteLength &&
      Array.from(stageAfterDifferentMetadata).every((value, index) => value === bytes[index])
    stageAfterDifferentMetadata.fill(0)
    let futureSchemaRejected = false
    await mutateStoredStage(row => { row.storage_schema_version = 2 })
    try { await firstStore.stageImport(stageInput) }
    catch (error) { futureSchemaRejected = (error as { code?: unknown }).code === 'backup_unsupported' }
    const readStoredStageSchema = async (): Promise<number> => {
      const database = await new Promise<IDBDatabase>((resolve, reject) => {
        const opening = indexedDB.open(databaseName)
        opening.onsuccess = () => resolve(opening.result)
        opening.onerror = () => reject(opening.error)
      })
      try {
        const transaction = database.transaction('staged', 'readonly')
        const request = transaction.objectStore('staged').get(stagedName)
        return await new Promise<number>((resolve, reject) => {
          request.onsuccess = () => resolve((request.result as { storage_schema_version: number }).storage_schema_version)
          request.onerror = () => reject(request.error)
        })
      } finally { database.close() }
    }
    const futureSchemaStillPresent = await readStoredStageSchema()
    await mutateStoredStage(row => { row.storage_schema_version = 1 })

    // A fresh adapter instance must recover durable state, not a module flag.
    const restartedStore = createIndexedDbBackupStore({ databaseName })
    const reopened = await restartedStore.readPending()
    if (!reopened.pending || reopened.recovery_required || reopened.pending.backup_id !== backupId) throw new Error('New IndexedDB adapter did not recover pending package')
    const permit = await restartedStore.createPermit({ backup_id: backupId, payload_sha256: payloadSha, target_key: 'snapshot:server/trip/version/hash' })
    const currentBefore = await permit.isCurrent()
    const owned = await restartedStore.readPending()
    if (!owned.pending) throw new Error('Permit did not persist current target')
    const cleared = await restartedStore.clearCurrentTarget({
      ...owned.pending,
      phase: 'snapshots',
      snapshot_index: 1,
      current_target: null,
      updated_at: new Date().toISOString()
    })
    const currentAfterClear = await permit.isCurrent()

    const notYetVerifiedReceipt = {
      schema_version: 1 as const,
      backup_id: backupId,
      payload_sha256: payloadSha,
      restored_at: new Date().toISOString(),
      status: 'restored' as const
    }
    let earlyReceiptRejected = false
    try { await restartedStore.completeImport(notYetVerifiedReceipt) }
    catch { earlyReceiptRejected = true }
    const earlyReceipt = await restartedStore.readReceipt(backupId)

    const verifyPending = await restartedStore.appendPending({
      ...cleared,
      phase: 'verify',
      updated_at: new Date().toISOString()
    })
    await restartedStore.completeImport(notYetVerifiedReceipt)
    const completed = await restartedStore.readPending()
    const storedReceipt = await restartedStore.readReceipt(backupId)
    await restartedStore.completeImport(notYetVerifiedReceipt)
    const receiptAfterReplay = await firstStore.readReceipt(backupId)

    let differentHashRejected = false
    try {
      await restartedStore.completeImport({ ...notYetVerifiedReceipt, payload_sha256: 'c'.repeat(64) })
    } catch (error) { differentHashRejected = (error as { code?: unknown }).code === 'backup_conflict' }
    const finalReceipt = await restartedStore.readReceipt(backupId)
    return {
      pendingRecovered: reopened.pending.backup_id === backupId,
      recoveryRequired: reopened.recovery_required,
      indexedDbStageRepairMatches,
      differentMetadataRejected,
      differentMetadataLeftOriginal,
      futureSchemaRejected,
      futureSchemaStillPresent: futureSchemaStillPresent === 2,
      permitWasCurrent: currentBefore,
      permitInvalidatedAfterTargetClear: !currentAfterClear,
      clearAdvancedIndex: cleared.snapshot_index === 1,
      earlyReceiptRejected,
      earlyReceiptAbsent: earlyReceipt === null,
      verifyPhaseReached: verifyPending.phase === 'verify',
      completedHasNoPending: completed.pending === null,
      receiptPersisted: storedReceipt?.payload_sha256 === payloadSha,
      replayReceiptSame: receiptAfterReplay?.payload_sha256 === payloadSha && receiptAfterReplay.restored_at === notYetVerifiedReceipt.restored_at,
      differentHashRejected,
      originalReceiptRetained: finalReceipt?.payload_sha256 === payloadSha,
      databaseName
    }
  })
  expect(result).toMatchObject({
    pendingRecovered: true,
    recoveryRequired: false,
    indexedDbStageRepairMatches: true,
    differentMetadataRejected: true,
    differentMetadataLeftOriginal: true,
    futureSchemaRejected: true,
    futureSchemaStillPresent: true,
    permitWasCurrent: true,
    permitInvalidatedAfterTargetClear: true,
    clearAdvancedIndex: true,
    earlyReceiptRejected: true,
    earlyReceiptAbsent: true,
    verifyPhaseReached: true,
    completedHasNoPending: true,
    receiptPersisted: true,
    replayReceiptSame: true,
    differentHashRejected: true,
    originalReceiptRetained: true
  })
})

test('a service-level interrupted restore remains locked in a fresh Page and resumes the same file to full readback', async ({ page, browser }) => {
  await page.goto(`${APP_ORIGIN}/mobile`)
  const backup = await page.evaluate(async () => {
    const now = '2026-10-19T12:00:00Z'
    const payload = {
      schema_version: 1,
      server_id: 'a1f19ff0-e5d0-4492-8f75-5afe812cb0b3',
      trip_id: 'b1f19ff0-e5d0-4492-8f75-5afe812cb0b3',
      trip_version_id: 'c1f19ff0-e5d0-4492-8f75-5afe812cb0b3',
      version_no: 1,
      plan_hash: 'a'.repeat(64),
      trip_created_at: '2026-10-19T10:00:00Z',
      exported_at: now,
      plan: {
        city: '杭州', start_date: '2026-10-20', end_date: '2026-10-20',
        days: [{ date: '2026-10-20', day_index: 0, description: 'M4服务中断续传', transportation: '步行', accommodation: '西湖附近', hotel: null,
          attractions: [{ name: '浙江省博物馆', address: '杭州', location: { longitude: 120.13, latitude: 30.26 }, visit_duration: 60, description: '隔离恢复样本' }], meals: [] }],
        weather_info: [], overall_suggestions: '仅供本机备份恢复链路验收。', budget: null
      },
      hotel_selection: null,
      readiness: { state: 'absent', run_id: null, trip_version_id: null, plan_hash: null, captured_at: null, items: [] },
      tickets: { state: 'absent', run_id: null, trip_version_id: null, plan_hash: null, captured_at: null, items: [] }
    }
    const payloadJson = JSON.stringify(payload)
    const payloadHash = await crypto.subtle.digest('SHA-256', new TextEncoder().encode(payloadJson))
    const payloadSha = Array.from(new Uint8Array(payloadHash), value => value.toString(16).padStart(2, '0')).join('')
    const wire = { schema_version: 1 as const, payload_json: payloadJson, payload_sha256: payloadSha }
    const { createSnapshotStore } = await import('/src/mobile/snapshot-store.ts')
    await createSnapshotStore().save(wire, {
      server_id: payload.server_id,
      expected: {
        trip_id: payload.trip_id, trip_version_id: payload.trip_version_id, version_no: payload.version_no,
        plan_hash: payload.plan_hash, city: payload.plan.city, start_date: payload.plan.start_date,
        end_date: payload.plan.end_date, updated_at: payload.exported_at
      },
      isSessionCurrent: () => true
    })
    const { personalBackupService } = await import('/src/mobile/backup-service.ts')
    const artifact = await personalBackupService.createBackup()
    if (!artifact.browser_blob) throw new Error('Browser backup export did not produce a file Blob')
    const bytes = new Uint8Array(await artifact.browser_blob.arrayBuffer())
    return { file_name: artifact.file_name, bytes: Array.from(bytes) }
  })
  const packageBuffer = Buffer.from(backup.bytes)
  const targetContext = await browser.newContext({ viewport: { width: 390, height: 844 } })
  try {
    const interruptedPage = await targetContext.newPage()
    await interruptedPage.goto(`${APP_ORIGIN}/mobile`)
    await expect(interruptedPage.getByTestId('empty-trips')).toBeVisible()
    await interruptedPage.evaluate(() => {
      const originalAdd = IDBObjectStore.prototype.add
      const state = window as Window & { __m4SnapshotAddFailures?: number }
      state.__m4SnapshotAddFailures = 0
      Object.defineProperty(IDBObjectStore.prototype, 'add', {
        configurable: true,
        writable: true,
        value: function(this: IDBObjectStore, ...args: unknown[]) {
          if (this.name === 'snapshots' && state.__m4SnapshotAddFailures === 0) {
            state.__m4SnapshotAddFailures = 1
            throw new DOMException('Injected one-time snapshot write failure', 'UnknownError')
          }
          return Reflect.apply(originalAdd, this, args) as IDBRequest<IDBValidKey>
        }
      })
    })
    await interruptedPage.getByTestId('open-mobile-backup').click()
    await interruptedPage.getByTestId('personal-backup-file').setInputFiles({ name: backup.file_name, mimeType: 'application/json', buffer: packageBuffer })
    await expect(interruptedPage.getByTestId('backup-preview')).toBeVisible()
    await interruptedPage.getByTestId('confirm-backup-restore').check()
    await interruptedPage.getByTestId('restore-personal-backup').click()
    await expect(interruptedPage.getByTestId('backup-import-status')).toContainText('未能确认操作完成')
    await expect(interruptedPage.getByTestId('backup-pending-alert')).toBeVisible()
    const injectedFailures = await interruptedPage.evaluate(() => (window as Window & { __m4SnapshotAddFailures?: number }).__m4SnapshotAddFailures)
    expect(injectedFailures).toBe(1)
    const interruptedState = await interruptedPage.evaluate(async () => {
      const { PERSONAL_BACKUP_DATABASE_NAME, personalBackupStore } = await import('/src/mobile/backup-store.ts')
      const pending = (await personalBackupStore.readPending()).pending
      if (!pending?.current_target) throw new Error('Injected target failure did not leave an owned in-flight target')
      const database = await new Promise<IDBDatabase>((resolve, reject) => {
        const opening = indexedDB.open(PERSONAL_BACKUP_DATABASE_NAME)
        opening.onsuccess = () => resolve(opening.result)
        opening.onerror = () => reject(opening.error || new Error('Could not open the isolated backup database'))
      })
      try {
        await new Promise<void>((resolve, reject) => {
          const transaction = database.transaction('staged', 'readwrite')
          const staged = transaction.objectStore('staged')
          const request = staged.get(pending.staged_file_name)
          let failure: Error | null = null
          request.onsuccess = () => {
            const row = request.result as Record<string, unknown> | undefined
            if (!row) {
              failure = new Error('The interrupted package stage is missing')
              transaction.abort()
              return
            }
            row.bytes = new Blob([new TextEncoder().encode('truncated-private-stage')], { type: 'application/json' })
            staged.put(row)
          }
          request.onerror = () => { failure = request.error || new Error('Could not read the interrupted stage'); transaction.abort() }
          transaction.oncomplete = () => resolve()
          transaction.onerror = () => reject(failure || transaction.error || new Error('Could not corrupt only the isolated M4 stage'))
          transaction.onabort = () => reject(failure || transaction.error || new Error('Stage corruption transaction aborted'))
        })
        return { current_target: pending.current_target, staged_file_name: pending.staged_file_name }
      } finally { database.close() }
    })
    expect(interruptedState.current_target).toMatch(/^snapshot:/)
    expect(interruptedState.staged_file_name).toMatch(/^[0-9a-f-]{36}-[0-9a-f]{64}\.json$/)
    await interruptedPage.close()

    const recoveryPage = await targetContext.newPage()
    await recoveryPage.goto(`${APP_ORIGIN}/mobile`)
    await expect(recoveryPage).toHaveURL(/\/mobile\/backup\?resume=1$/)
    await expect(recoveryPage.getByTestId('backup-pending-alert')).toBeVisible()
    await expect(recoveryPage.getByTestId('backup-navigation-locked')).toBeVisible()
    await recoveryPage.getByTestId('personal-backup-file').setInputFiles({ name: backup.file_name, mimeType: 'application/json', buffer: packageBuffer })
    await expect(recoveryPage.getByTestId('backup-import-resume-preview')).toBeVisible()
    await recoveryPage.getByTestId('confirm-backup-restore').check()
    await recoveryPage.getByTestId('restore-personal-backup').click()
    await expect(recoveryPage.getByTestId('backup-import-status')).toContainText('本机恢复已确认')
    await expect(recoveryPage.getByTestId('backup-pending-alert')).toHaveCount(0)
    await recoveryPage.getByRole('link', { name: '返回行旅计划' }).click()
    await expect(recoveryPage.getByTestId('saved-trip-item')).toContainText('杭州')
    await recoveryPage.getByTestId('open-saved-trip').click()
    await expect(recoveryPage.getByTestId('offline-trip-detail')).toContainText('浙江省博物馆')
  } finally {
    await targetContext.close()
  }
})

test('M4 append-only Filesystem journal recovers a torn tail, rejects unknown schema, and keeps IO growth linear', async ({ page }, testInfo) => {
  await page.goto(`${APP_ORIGIN}/mobile`)
  const result = await page.evaluate(async () => {
    const { createFilesystemBackupStore } = await import('/src/mobile/backup-store.ts')
    const files = new Map<string, { text: string | null; base64: string | null; size: number }>()
    const directories = new Set<string>()
    const counters = { readdir: 0, readFile: 0, writeFile: 0, stat: 0, rename: 0, deleteFile: 0 }
    const fullPath = (path: string, directory: unknown) => `${String(directory)}:${path}`
    const missing = () => Object.assign(new Error('File does not exist'), { code: 'ENOENT' })
    const addDirectoryTree = (key: string) => {
      const parts = key.split('/')
      let current = parts[0]!
      directories.add(current)
      for (const part of parts.slice(1)) { current = `${current}/${part}`; directories.add(current) }
    }
    const fakeFilesystem = {
      async stat({ path, directory }: { path: string; directory: unknown }) {
        counters.stat += 1
        const key = fullPath(path, directory)
        const file = files.get(key)
        if (file) return { type: 'file', size: file.size }
        if (directories.has(key) || [...files.keys()].some(item => item.startsWith(`${key}/`)) || [...directories].some(item => item.startsWith(`${key}/`))) {
          return { type: 'directory', size: 0 }
        }
        throw missing()
      },
      async mkdir({ path, directory }: { path: string; directory: unknown }) {
        addDirectoryTree(fullPath(path, directory))
      },
      async readdir({ path, directory }: { path: string; directory: unknown }) {
        counters.readdir += 1
        const parent = fullPath(path, directory)
        if (!directories.has(parent)) throw missing()
        const prefix = `${parent}/`
        const names = new Map<string, string>()
        for (const key of directories) {
          if (!key.startsWith(prefix)) continue
          const remainder = key.slice(prefix.length)
          if (remainder && !remainder.includes('/')) names.set(remainder, 'directory')
          else if (remainder) names.set(remainder.split('/')[0]!, 'directory')
        }
        for (const key of files.keys()) {
          if (!key.startsWith(prefix)) continue
          const remainder = key.slice(prefix.length)
          if (remainder && !remainder.includes('/')) names.set(remainder, 'file')
          else if (remainder) names.set(remainder.split('/')[0]!, 'directory')
        }
        return { files: [...names].map(([name, type]) => ({ name, type })) }
      },
      async writeFile(options: { path: string; directory: unknown; data: string; encoding?: string }) {
        counters.writeFile += 1
        const key = fullPath(options.path, options.directory)
        addDirectoryTree(key.slice(0, key.lastIndexOf('/')))
        if (options.encoding === 'utf8') {
          files.set(key, { text: options.data, base64: null, size: new TextEncoder().encode(options.data).byteLength })
        } else {
          const binary = atob(options.data)
          files.set(key, { text: null, base64: options.data, size: binary.length })
        }
        return { uri: key }
      },
      async readFile(options: { path: string; directory: unknown; encoding?: string }) {
        counters.readFile += 1
        const file = files.get(fullPath(options.path, options.directory))
        if (!file) throw missing()
        if (options.encoding === 'utf8') {
          if (file.text === null) throw new Error('Cannot decode raw fixture as text')
          return { data: file.text }
        }
        if (file.base64 === null) throw new Error('Cannot decode text fixture as raw base64')
        return { data: file.base64 }
      },
      async rename(options: { from: string; to: string; directory: unknown }) {
        counters.rename += 1
        const source = fullPath(options.from, options.directory)
        const target = fullPath(options.to, options.directory)
        const file = files.get(source)
        if (!file) throw missing()
        if (files.has(target)) throw new Error('Destination already exists')
        addDirectoryTree(target.slice(0, target.lastIndexOf('/')))
        files.set(target, file)
        files.delete(source)
        return { uri: target }
      },
      async deleteFile(options: { path: string; directory: unknown }) {
        counters.deleteFile += 1
        const key = fullPath(options.path, options.directory)
        if (!files.delete(key)) throw missing()
      }
    }

    const root = 'trip-planner/mobile-backups/journal-qa'
    const store = createFilesystemBackupStore(fakeFilesystem as never, { dataRoot: root, cacheRoot: 'trip-planner/mobile-backup-export/journal-qa' })
    const backupId = 'a7f19ff0-e5d0-4492-8f75-5afe812cb0b3'
    const payloadSha = 'd'.repeat(64)
    const bytes = new TextEncoder().encode('{"native":"filesystem-fixture"}')
    const digest = await crypto.subtle.digest('SHA-256', bytes)
    const fileSha = Array.from(new Uint8Array(digest), value => value.toString(16).padStart(2, '0')).join('')
    const stagedName = `${backupId}-${fileSha}.json`
    const time = new Date(Date.now() - 60_000).toISOString()
    const exportBytes = new TextEncoder().encode('{"export":"cache-fixture"}')
    const exportDigest = await crypto.subtle.digest('SHA-256', exportBytes)
    const exportSha = Array.from(new Uint8Array(exportDigest), value => value.toString(16).padStart(2, '0')).join('')
    const exportName = 'c7f19ff0-e5d0-4492-8f75-5afe812cb0b3.json'
    const exportWritten = await store.writeExportCache(exportName, exportBytes, exportSha)
    const exportRead = await store.readExportCache(exportName, exportBytes.byteLength, exportSha)
    const cacheReadbackMatches = exportWritten.byteLength === exportRead.byteLength && exportWritten.every((value, index) => value === exportRead[index])
    await store.cleanupExport(exportName)
    const stageInput = { backup_id: backupId, payload_sha256: payloadSha, file_sha256: fileSha, file_size: bytes.byteLength, bytes }
    await store.stageImport(stageInput)
    const stagedPathSuffix = `:${root}/staged/${stagedName}`
    const stagedPath = [...files.keys()].find(key => key.endsWith(stagedPathSuffix))
    if (!stagedPath) throw new Error('Initial private stage file is missing')
    const partialBytes = btoa('truncated-stage')
    files.set(stagedPath, { text: null, base64: partialBytes, size: atob(partialBytes).length })
    await store.stageImport(stageInput)
    const repairedBytes = await store.readStagedImport({ file_name: stagedName, file_sha256: fileSha, file_size: bytes.byteLength })
    const filesystemStageRepairMatches = repairedBytes.byteLength === bytes.byteLength &&
      Array.from(repairedBytes).every((value, index) => value === bytes[index])
    repairedBytes.fill(0)
    const sidecarPath = [...files.keys()].find(key => key.endsWith(`${stagedPathSuffix}.meta.json`))
    if (!sidecarPath) throw new Error('Stage metadata sidecar is missing')
    files.delete(sidecarPath)
    await store.stageImport(stageInput)
    const repairedSidecar = await store.readStagedImport({ file_name: stagedName, file_sha256: fileSha, file_size: bytes.byteLength })
    const filesystemSidecarRepairMatches = repairedSidecar.byteLength === bytes.byteLength &&
      Array.from(repairedSidecar).every((value, index) => value === bytes[index])
    repairedSidecar.fill(0)
    let pending = await store.beginPending({
      schema_version: 1, backup_id: backupId, payload_sha256: payloadSha, file_sha256: fileSha,
      file_size: bytes.byteLength, staged_file_name: stagedName, phase: 'staged', current_target: null,
      snapshot_index: 0, notebook_revision_index: 0, notebook_receipt_index: 0, inbox_draft_index: 0,
      inbox_asset_index: 0, inbox_submission_index: 0, inbox_outcome_index: 0, inbox_receipt_index: 0,
      inbox_status_index: 0, inbox_deletion_index: 0, created_at: time, updated_at: time
    })

    // A new native adapter must rebuild/verify the persisted append-only chain.
    const restarted = createFilesystemBackupStore(fakeFilesystem as never, { dataRoot: root, cacheRoot: 'trip-planner/mobile-backup-export/journal-qa' })
    const reopened = await restarted.readPending()
    if (!reopened.pending || reopened.recovery_required) throw new Error('Filesystem journal did not reopen cleanly')
    pending = reopened.pending

    const measured = { ...counters }
    for (let index = 1; index <= 20; index += 1) {
      const permit = await restarted.createPermit({ backup_id: backupId, payload_sha256: payloadSha, target_key: `snapshot:target-${index}` })
      if (!await permit.isCurrent()) throw new Error(`Permit ${index} was not current after durable owner write`)
      const state = await restarted.readPending()
      if (!state.pending) throw new Error('Pending journal disappeared during advance')
      pending = await restarted.clearCurrentTarget({
        ...state.pending,
        phase: 'snapshots',
        snapshot_index: index,
        current_target: null,
        updated_at: new Date().toISOString()
      })
    }
    const measuredIO = {
      readdir: counters.readdir - measured.readdir,
      readFile: counters.readFile - measured.readFile,
      writeFile: counters.writeFile - measured.writeFile,
      stat: counters.stat - measured.stat,
      rename: counters.rename - measured.rename,
      deleteFile: counters.deleteFile - measured.deleteFile
    }

    const journalDir = `:${root}/journal/`
    const journalFiles = [...files.entries()].filter(([key]) => key.includes(journalDir) && /j[0-9]{12}-[0-9a-f]{64}\.json$/.test(key.slice(key.indexOf(journalDir) + journalDir.length)))
    const lastJournal = journalFiles.sort((left, right) => left[0].localeCompare(right[0])).at(-1)
    if (!lastJournal?.[1].text) throw new Error('No finalized journal entry to tear')
    files.set(lastJournal[0], { text: '{"schema_version":', base64: null, size: 18 })
    const torn = await restarted.readPending()
    if (!torn.pending || !torn.recovery_required) throw new Error('Torn latest journal did not preserve old valid pending')
    if (torn.rebuild_initial_allowed) throw new Error('A prior pending package was incorrectly classified as an initial rebuild')
    // The last valid journal says target 20 may still be in-flight because
    // the torn entry was the target-clear checkpoint. Reauthorize that exact
    // target, not a later one, and let the existing store make it idempotent.
    const permit = await restarted.createPermit({ backup_id: backupId, payload_sha256: payloadSha, target_key: 'snapshot:target-20' })
    if (!await permit.isCurrent()) throw new Error('Same-package permit did not recover the torn tail')
    const repaired = await restarted.readPending()
    if (!repaired.pending || repaired.recovery_required || repaired.pending.current_target !== 'snapshot:target-20') {
      throw new Error('Valid append did not close the recoverable torn tail')
    }

    const unknownRoot = `${root}-unknown`
    const unknownStore = createFilesystemBackupStore(fakeFilesystem as never, { dataRoot: unknownRoot, cacheRoot: 'trip-planner/mobile-backup-export/journal-qa' })
    const unknownId = 'b7f19ff0-e5d0-4492-8f75-5afe812cb0b3'
    const unknownPayloadSha = 'e'.repeat(64)
    const unknownBytes = new TextEncoder().encode('{"unknown":"schema-fixture"}')
    const unknownDigest = await crypto.subtle.digest('SHA-256', unknownBytes)
    const unknownFileSha = Array.from(new Uint8Array(unknownDigest), value => value.toString(16).padStart(2, '0')).join('')
    const unknownName = `${unknownId}-${unknownFileSha}.json`
    const unknownStageInput = { backup_id: unknownId, payload_sha256: unknownPayloadSha, file_sha256: unknownFileSha, file_size: unknownBytes.byteLength, bytes: unknownBytes }
    const dataPrefix = [...files.keys()].find(key => key.includes(`:${root}/journal/`))?.split(':')[0]
    if (!dataPrefix) throw new Error('Could not determine fake Directory.Data namespace')
    const unknownStagePath = `${dataPrefix}:${unknownRoot}/staged/${unknownName}`
    // First-stage file was interrupted before its sidecar or pending journal existed.
    const firstStageBytes = btoa('partial-first-stage')
    files.set(unknownStagePath, { text: null, base64: firstStageBytes, size: atob(firstStageBytes).length })
    await unknownStore.stageImport(unknownStageInput)
    const repairedFirstStage = await unknownStore.readStagedImport({ file_name: unknownName, file_sha256: unknownFileSha, file_size: unknownBytes.byteLength })
    const firstStageRecovered = repairedFirstStage.byteLength === unknownBytes.byteLength &&
      Array.from(repairedFirstStage).every((value, index) => value === unknownBytes[index])
    repairedFirstStage.fill(0)
    const initialPending = {
      schema_version: 1, backup_id: unknownId, payload_sha256: unknownPayloadSha, file_sha256: unknownFileSha,
      file_size: unknownBytes.byteLength, staged_file_name: unknownName, phase: 'staged', current_target: null,
      snapshot_index: 0, notebook_revision_index: 0, notebook_receipt_index: 0, inbox_draft_index: 0,
      inbox_asset_index: 0, inbox_submission_index: 0, inbox_outcome_index: 0, inbox_receipt_index: 0,
      inbox_status_index: 0, inbox_deletion_index: 0, created_at: time, updated_at: time
    } as const
    await unknownStore.beginPending(initialPending)
    const unknownJournalDir = `:${unknownRoot}/journal/`
    const unknownEntry = [...files.entries()].find(([key]) => key.includes(unknownJournalDir) && key.endsWith('.json'))
    if (!unknownEntry?.[1].text) throw new Error('No journal entry to mark unsupported')
    // Simulate the final file of the first pending append being torn before an
    // owner permit could be created or any domain row could be written.
    files.set(unknownEntry[0], { text: '{"schema_version":', base64: null, size: 18 })
    const initialTorn = await unknownStore.readPending()
    const initialRebuildAllowed = initialTorn.pending === null && initialTorn.recovery_required && initialTorn.rebuild_initial_allowed
    await unknownStore.beginPending(initialPending)
    const initialRepaired = await unknownStore.readPending()
    const initialJournalRepaired = !!initialRepaired.pending && !initialRepaired.recovery_required && !initialRepaired.rebuild_initial_allowed
    const latestUnknownEntry = [...files.entries()].filter(([key]) => key.includes(unknownJournalDir) && key.endsWith('.json')).sort((left, right) => left[0].localeCompare(right[0])).at(-1)
    if (!latestUnknownEntry?.[1].text) throw new Error('No repaired journal entry to mark unsupported')
    const unknownRecord = JSON.parse(latestUnknownEntry[1].text) as Record<string, unknown>
    unknownRecord.schema_version = 2
    const unknownText = JSON.stringify(unknownRecord)
    files.set(latestUnknownEntry[0], { text: unknownText, base64: null, size: new TextEncoder().encode(unknownText).byteLength })
    let unsupportedRejected = false
    try { await unknownStore.readPending() }
    catch (error) { unsupportedRejected = (error as { code?: unknown }).code === 'backup_unsupported' }

    // A detached owner chain is positive evidence that a target may already
    // have been authorized. Losing every journal entry must not make it
    // eligible for the narrow initial-rebuild path.
    const ownerRoot = `${root}-owner`
    const ownerStore = createFilesystemBackupStore(fakeFilesystem as never, { dataRoot: ownerRoot, cacheRoot: 'trip-planner/mobile-backup-export/journal-qa' })
    await ownerStore.stageImport(unknownStageInput)
    await ownerStore.beginPending(initialPending)
    const orphanPermit = await ownerStore.createPermit({ backup_id: unknownId, payload_sha256: unknownPayloadSha, target_key: 'snapshot:possibly-written' })
    if (!await orphanPermit.isCurrent()) throw new Error('Owner evidence was not durably established')
    const ownerJournalDir = `:${ownerRoot}/journal/`
    const orphanJournalPaths = [...files.keys()].filter(key => key.includes(ownerJournalDir) && key.endsWith('.json'))
    if (orphanJournalPaths.length === 0) throw new Error('Owner fixture did not create journal evidence')
    for (const path of orphanJournalPaths) files.delete(path)
    const ownerWithoutJournal = await ownerStore.readPending()
    const ownerHistoryBlocksInitialRebuild = ownerWithoutJournal.pending === null &&
      ownerWithoutJournal.recovery_required && !ownerWithoutJournal.rebuild_initial_allowed
    let beginWithOrphanOwnerRejected = false
    try { await ownerStore.beginPending(initialPending) }
    catch (error) { beginWithOrphanOwnerRejected = (error as { code?: unknown }).code === 'backup_pending' }

    return {
      reopenedPending: pending.backup_id === backupId,
      cacheReadbackMatches,
      filesystemStageRepairMatches,
      filesystemSidecarRepairMatches,
      firstStageRecovered,
      initialRebuildAllowed,
      initialJournalRepaired,
      tornRecovered: !!repaired.pending,
      unsupportedRejected,
      ownerHistoryBlocksInitialRebuild,
      beginWithOrphanOwnerRejected,
      measuredIO
    }
  })
  expect(result.reopenedPending).toBe(true)
  expect(result.cacheReadbackMatches).toBe(true)
  expect(result.filesystemStageRepairMatches).toBe(true)
  expect(result.filesystemSidecarRepairMatches).toBe(true)
  expect(result.firstStageRecovered).toBe(true)
  expect(result.initialRebuildAllowed).toBe(true)
  expect(result.initialJournalRepaired).toBe(true)
  expect(result.tornRecovered).toBe(true)
  expect(result.unsupportedRejected).toBe(true)
  expect(result.ownerHistoryBlocksInitialRebuild).toBe(true)
  expect(result.beginWithOrphanOwnerRejected).toBe(true)
  // Counts are deliberately generous but reject an O(N²) full-history read on every permit/append.
  expect(result.measuredIO.readdir).toBeLessThan(600)
  expect(result.measuredIO.readFile).toBeLessThan(1_000)
  console.log(`M4 fake Filesystem IO counts (20 target advances): ${JSON.stringify(result.measuredIO)}`)
  await testInfo.attach('m4-journal-filesystem-io-counts.json', {
    body: JSON.stringify(result.measuredIO, null, 2),
    contentType: 'application/json'
  })
})

test('a persisted M4 pending record sends a fresh Page to the offline backup recovery gate', async ({ page }) => {
  await page.goto(`${APP_ORIGIN}/mobile`)
  const backupId = 'd7f19ff0-e5d0-4492-8f75-5afe812cb0b3'
  const payloadSha = 'f'.repeat(64)
  let beganPending = false
  let gatePage: Page | null = null
  const requests: string[] = []
  try {
    await page.evaluate(async ({ backupId, payloadSha }) => {
      const { createIndexedDbBackupStore } = await import('/src/mobile/backup-store.ts')
      const store = createIndexedDbBackupStore()
      const bytes = new TextEncoder().encode('{"route":"pending-gate-fixture"}')
      const rawDigest = await crypto.subtle.digest('SHA-256', bytes)
      const fileSha = Array.from(new Uint8Array(rawDigest), value => value.toString(16).padStart(2, '0')).join('')
      await store.stageImport({ backup_id: backupId, payload_sha256: payloadSha, file_sha256: fileSha, file_size: bytes.byteLength, bytes })
      await store.beginPending({
        schema_version: 1,
        backup_id: backupId,
        payload_sha256: payloadSha,
        file_sha256: fileSha,
        file_size: bytes.byteLength,
        staged_file_name: `${backupId}-${fileSha}.json`,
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
        created_at: new Date(Date.now() - 60_000).toISOString(),
        updated_at: new Date().toISOString()
      })
    }, { backupId, payloadSha })
    beganPending = true

    gatePage = await page.context().newPage()
    gatePage.on('request', request => {
      const url = new URL(request.url())
      if (url.pathname.startsWith('/api/') || url.pathname === '/health' || url.pathname.startsWith('/health/')) {
        requests.push(`${request.method()} ${url.pathname}`)
      }
    })
    await gatePage.goto(`${APP_ORIGIN}/mobile/inbox`)
    await expect(gatePage).toHaveURL(/\/mobile\/backup\?resume=1$/)
    await expect(gatePage.getByTestId('backup-pending-alert')).toBeVisible()
    await expect(gatePage.getByTestId('backup-navigation-locked')).toBeVisible()
    expect(requests).toEqual([])

    await page.evaluate(async ({ backupId, payloadSha }) => {
      const { createIndexedDbBackupStore } = await import('/src/mobile/backup-store.ts')
      await createIndexedDbBackupStore().cancelPending({ backup_id: backupId, payload_sha256: payloadSha })
    }, { backupId, payloadSha })
    beganPending = false
    await gatePage.goto(`${APP_ORIGIN}/mobile`)
    await expect(gatePage).toHaveURL(/\/mobile$/)
  } finally {
    if (beganPending) {
      try {
        await page.evaluate(async ({ backupId, payloadSha }) => {
          const { createIndexedDbBackupStore } = await import('/src/mobile/backup-store.ts')
          await createIndexedDbBackupStore().cancelPending({ backup_id: backupId, payload_sha256: payloadSha })
        }, { backupId, payloadSha })
      } catch { /* The isolated context is discarded by Playwright on teardown. */ }
    }
    await gatePage?.close()
  }
})
