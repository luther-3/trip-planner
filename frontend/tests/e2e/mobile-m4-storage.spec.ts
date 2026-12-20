import { expect, test } from '@playwright/test'

const APP_ORIGIN = process.env.E2E_BASE_URL || 'http://127.0.0.1:5182'
const pngBase64 = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='
const now = '2026-10-18T10:00:00.000Z'

function makeSnapshot() {
  const serverId = 'a7f19ff0-e5d0-4492-8f75-5afe812cb0b3'
  const tripId = 'b7f19ff0-e5d0-4492-8f75-5afe812cb0b3'
  const versionId = 'c7f19ff0-e5d0-4492-8f75-5afe812cb0b3'
  const planHash = 'a'.repeat(64)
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
      overall_suggestions: '原始 Unicode：西湖🌙'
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
  }
}

test('M4 Snapshot and Inbox portable records round-trip byte-exactly through Filesystem and IndexedDB', async ({ page }) => {
  test.setTimeout(90_000)
  await page.route('**/api/**', route => route.abort())
  await page.goto(`${APP_ORIGIN}/mobile`)

  const result = await page.evaluate(async ({ snapshotTemplate, pngBase64 }) => {
    const fixedNow = '2026-10-18T10:00:00.000Z'
    const snapshotModule = await import(`${location.origin}/src/mobile/snapshot-store.ts`)
    const snapshotValidation = await import(`${location.origin}/src/mobile/snapshot-validation.ts`)
    const inboxModule = await import(`${location.origin}/src/mobile/inbox-store.ts`)
    const inboxValidation = await import(`${location.origin}/src/mobile/inbox-validation.ts`)
    const backupValidation = await import(`${location.origin}/src/mobile/backup-validation.ts`)

    const makeFilesystem = () => {
      type Entry = { type: 'file'; bytes: Uint8Array } | { type: 'directory'; bytes: Uint8Array }
      const entries = new Map<string, Entry>()
      const readFailures = new Set<string>()
      const fullPath = (directory: unknown, path: string) => `${String(directory)}:${path.replace(/^\/+/, '')}`
      const missing = () => Object.assign(new Error('No such file or directory'), { code: 'OS-PLUG-FILE-0008' })
      const parentKeys = (key: string) => {
        const parts = key.split('/')
        const parents: string[] = []
        for (let index = 1; index < parts.length; index += 1) parents.push(parts.slice(0, index).join('/'))
        return parents
      }
      const ensureParents = (key: string) => {
        for (const parent of parentKeys(key)) if (!entries.has(parent)) entries.set(parent, { type: 'directory', bytes: new Uint8Array() })
      }
      const fakeFilesystem = {
        async stat({ path, directory }: { path: string; directory: unknown }) {
          const key = fullPath(directory, path)
          const entry = entries.get(key)
          if (entry) return { type: entry.type, size: entry.bytes.byteLength }
          if ([...entries.keys()].some(item => item.startsWith(`${key}/`))) return { type: 'directory', size: 0 }
          throw missing()
        },
        async mkdir({ path, directory, recursive }: { path: string; directory: unknown; recursive?: boolean }) {
          const key = fullPath(directory, path)
          if (recursive) ensureParents(key)
          entries.set(key, { type: 'directory', bytes: new Uint8Array() })
        },
        async readdir({ path, directory }: { path: string; directory: unknown }) {
          const key = fullPath(directory, path)
          if (!entries.has(key) && ![...entries.keys()].some(item => item.startsWith(`${key}/`))) throw missing()
          const children = new Map<string, 'file' | 'directory'>()
          for (const [item, entry] of entries) {
            if (!item.startsWith(`${key}/`)) continue
            const rest = item.slice(key.length + 1)
            const name = rest.split('/')[0]!
            if (!children.has(name)) children.set(name, rest.includes('/') ? 'directory' : entry.type)
          }
          return { files: [...children].map(([name, type]) => ({ name, type })) }
        },
        async writeFile({ path, directory, data, encoding }: { path: string; directory: unknown; data: string; encoding?: string }) {
          const key = fullPath(directory, path)
          ensureParents(key)
          const bytes = encoding === 'utf8'
            ? new TextEncoder().encode(data)
            : Uint8Array.from(atob(data), character => character.charCodeAt(0))
          entries.set(key, { type: 'file', bytes })
        },
        async readFile({ path, directory, encoding }: { path: string; directory: unknown; encoding?: string }) {
          const key = fullPath(directory, path)
          if (readFailures.has(key)) throw Object.assign(new Error('Fixture read failure'), { code: 'EACCES' })
          const entry = entries.get(key)
          if (!entry || entry.type !== 'file') throw missing()
          const binary = [...entry.bytes].map(byte => String.fromCharCode(byte)).join('')
          return { data: encoding === 'utf8' ? new TextDecoder().decode(entry.bytes) : btoa(binary) }
        },
        async rename({ from, to, directory, toDirectory }: { from: string; to: string; directory: unknown; toDirectory?: unknown }) {
          const source = fullPath(directory, from)
          const target = fullPath(toDirectory ?? directory, to)
          const entry = entries.get(source)
          if (!entry) throw missing()
          ensureParents(target)
          entries.set(target, { type: entry.type, bytes: entry.bytes.slice() })
          entries.delete(source)
        },
        async deleteFile({ path, directory }: { path: string; directory: unknown }) {
          const key = fullPath(directory, path)
          if (!entries.delete(key)) throw missing()
        },
        async rmdir({ path, directory, recursive }: { path: string; directory: unknown; recursive?: boolean }) {
          const key = fullPath(directory, path)
          const descendants = [...entries.keys()].filter(item => item.startsWith(`${key}/`))
          if (descendants.length && !recursive) throw new Error('Directory not empty')
          for (const item of descendants) entries.delete(item)
          entries.delete(key)
        }
      }
      return {
        fs: fakeFilesystem,
        async putText(path: string, value: string, directory: unknown = 'DATA') {
          const key = fullPath(directory, path)
          ensureParents(key)
          entries.set(key, { type: 'file', bytes: new TextEncoder().encode(value) })
        },
        rawText(path: string, directory: unknown = 'DATA') {
          const entry = entries.get(fullPath(directory, path))
          return entry?.type === 'file' ? new TextDecoder().decode(entry.bytes) : null
        },
        setReadFailure(path: string, directory: unknown = 'DATA') { readFailures.add(fullPath(directory, path)) },
        entryCount() { return entries.size }
      }
    }

    const openDatabase = (name: string) => new Promise<IDBDatabase>((resolve, reject) => {
      const request = indexedDB.open(name)
      request.onsuccess = () => resolve(request.result)
      request.onerror = () => reject(request.error)
    })
    const idbPut = async (databaseName: string, storeName: string, key: string, value: unknown) => {
      const database = await openDatabase(databaseName)
      await new Promise<void>((resolve, reject) => {
        let transaction: IDBTransaction
        try { transaction = database.transaction(storeName, 'readwrite') }
        catch (error) { database.close(); reject(error); return }
        transaction.objectStore(storeName).put(value, key)
        transaction.oncomplete = () => resolve()
        transaction.onerror = () => reject(transaction.error)
        transaction.onabort = () => reject(transaction.error)
      })
      database.close()
    }
    const captureCode = async (action: () => Promise<unknown>) => {
      try { await action(); return null }
      catch (error) { return (error as { code?: string }).code ?? (error instanceof Error ? error.name : 'unknown-error') }
    }
    const canonical = (value: unknown) => JSON.stringify(value, (_key, item) => item instanceof Uint8Array ? [...item] : item)
    const permit = (targetKey: string) => ({
      backup_id: 'a87f19ff-e5d0-4492-8f75-5afe812cb0b3',
      payload_sha256: 'c'.repeat(64),
      target_key: targetKey,
      isCurrent: async () => true
    })
    const directory = 'DATA'

    const runNativeRepairChecks = async (snapshotRecord: any, draftRecord: any) => {
      const snapshotPayload = JSON.parse(snapshotRecord.wire.payload_json)
      const snapshotRoot = 'm4-repair/snapshots'
      const snapshotPath = `${snapshotRoot}/${snapshotPayload.server_id}/${snapshotPayload.trip_id}/v${snapshotPayload.version_no}-${snapshotPayload.trip_version_id}-${snapshotRecord.wire.payload_sha256}.json`
      const snapshotKey = backupValidation.snapshotRestoreTargetKey(snapshotRecord)

      const halfSnapshotFs = makeFilesystem()
      await halfSnapshotFs.putText(snapshotPath, '{"storage_schema_version":1,', directory)
      const halfSnapshotStore = snapshotModule.createFilesystemSnapshotStore(halfSnapshotFs.fs, { root: snapshotRoot })
      const snapshotHalfWriteRepaired = await captureCode(() => halfSnapshotStore.restoreRecord(snapshotRecord, permit(snapshotKey))).then(async code =>
        code === null && canonical(await halfSnapshotStore.exportAll()) === canonical([snapshotRecord]))

      const differentSnapshotFs = makeFilesystem()
      const differentSnapshot = { ...snapshotRecord, saved_at: '2026-10-17T10:00:00.000Z' }
      await differentSnapshotFs.putText(snapshotPath, JSON.stringify(differentSnapshot), directory)
      const differentSnapshotStore = snapshotModule.createFilesystemSnapshotStore(differentSnapshotFs.fs, { root: snapshotRoot })
      const differentSnapshotRejected = await captureCode(() => differentSnapshotStore.restoreRecord(snapshotRecord, permit(snapshotKey)))
      const differentSnapshotPreserved = differentSnapshotFs.rawText(snapshotPath, directory) === JSON.stringify(differentSnapshot)

      const futureSnapshotFs = makeFilesystem()
      const futureSnapshot = { ...snapshotRecord, storage_schema_version: 2 }
      await futureSnapshotFs.putText(snapshotPath, JSON.stringify(futureSnapshot), directory)
      const futureSnapshotStore = snapshotModule.createFilesystemSnapshotStore(futureSnapshotFs.fs, { root: snapshotRoot })
      const futureSnapshotRejected = await captureCode(() => futureSnapshotStore.restoreRecord(snapshotRecord, permit(snapshotKey)))
      const futureSnapshotPreserved = futureSnapshotFs.rawText(snapshotPath, directory) === JSON.stringify(futureSnapshot)

      const inboxRoot = 'm4-repair/inbox'
      const draftId = JSON.parse(draftRecord.wire.payload_json).draft_id
      const draftPath = `${inboxRoot}/${draftId}/draft.json`
      const draftKey = backupValidation.inboxDraftRestoreTargetKey(draftId)

      const halfInboxFs = makeFilesystem()
      await halfInboxFs.putText(draftPath, '{"partial":', directory)
      const halfInboxStore = inboxModule.createFilesystemInboxStore(halfInboxFs.fs, { root: inboxRoot })
      const inboxHalfWriteRepaired = await captureCode(() => halfInboxStore.restoreDraft(draftRecord, new Map(), permit(draftKey))).then(async code => {
        const saved = await halfInboxStore.readDraft(draftId)
        return code === null && canonical(saved) === canonical(draftRecord)
      })

      const changedDraftValue = JSON.parse(draftRecord.wire.payload_json)
      changedDraftValue.text = `${changedDraftValue.text} changed`
      const changedDraftJson = JSON.stringify(changedDraftValue)
      const differentDraft = {
        ...draftRecord,
        wire: { ...draftRecord.wire, payload_json: changedDraftJson, payload_sha256: inboxValidation.inboxPayloadSha256(changedDraftJson) }
      }
      const differentInboxFs = makeFilesystem()
      await differentInboxFs.putText(draftPath, JSON.stringify(differentDraft), directory)
      const differentInboxStore = inboxModule.createFilesystemInboxStore(differentInboxFs.fs, { root: inboxRoot })
      const differentDraftRejected = await captureCode(() => differentInboxStore.restoreDraft(draftRecord, new Map(), permit(draftKey)))
      const differentDraftPreserved = differentInboxFs.rawText(draftPath, directory) === JSON.stringify(differentDraft)

      const futureInboxFs = makeFilesystem()
      const futureDraft = { ...draftRecord, storage_schema_version: 2 }
      await futureInboxFs.putText(draftPath, JSON.stringify(futureDraft), directory)
      const futureInboxStore = inboxModule.createFilesystemInboxStore(futureInboxFs.fs, { root: inboxRoot })
      const futureDraftRejected = await captureCode(() => futureInboxStore.restoreDraft(draftRecord, new Map(), permit(draftKey)))
      const futureDraftPreserved = futureInboxFs.rawText(draftPath, directory) === JSON.stringify(futureDraft)

      const oversizedFs = makeFilesystem()
      const oversizedText = 'x'.repeat(2 * 1024 * 1024 + 32)
      await oversizedFs.putText(draftPath, oversizedText, directory)
      const oversizedStore = inboxModule.createFilesystemInboxStore(oversizedFs.fs, { root: inboxRoot })
      const oversizedRejected = await captureCode(() => oversizedStore.restoreDraft(draftRecord, new Map(), permit(draftKey)))
      const oversizedPreserved = oversizedFs.rawText(draftPath, directory) === oversizedText

      const unreadableFs = makeFilesystem()
      await unreadableFs.putText(draftPath, JSON.stringify({ invalid: 'but unreadable' }), directory)
      unreadableFs.setReadFailure(draftPath, directory)
      const unreadableStore = inboxModule.createFilesystemInboxStore(unreadableFs.fs, { root: inboxRoot })
      const unreadableRejected = await captureCode(() => unreadableStore.restoreDraft(draftRecord, new Map(), permit(draftKey)))
      const unreadablePreserved = unreadableFs.rawText(draftPath, directory) === JSON.stringify({ invalid: 'but unreadable' })

      return {
        snapshotHalfWriteRepaired,
        differentSnapshotRejected: differentSnapshotRejected !== null,
        differentSnapshotPreserved,
        futureSnapshotRejected: futureSnapshotRejected !== null,
        futureSnapshotPreserved,
        inboxHalfWriteRepaired,
        differentDraftRejected: differentDraftRejected !== null,
        differentDraftPreserved,
        futureDraftRejected: futureDraftRejected !== null,
        futureDraftPreserved,
        oversizedRejected: oversizedRejected !== null,
        oversizedPreserved,
        unreadableRejected: unreadableRejected !== null,
        unreadablePreserved
      }
    }

    const runBackend = async (backend: 'filesystem' | 'indexeddb') => {
      const fixture = makeFilesystem()
      const tag = `${backend}-${crypto.randomUUID()}`
      const snapshotRoot = `m4-${tag}/snapshots`
      const inboxRoot = `m4-${tag}/inbox`
      const snapshotDatabase = `trip-planner.m4.snapshot.${tag}`
      const inboxDatabase = `trip-planner.m4.inbox.${tag}`
      const snapshotStore = backend === 'filesystem'
        ? snapshotModule.createFilesystemSnapshotStore(fixture.fs, { root: snapshotRoot })
        : snapshotModule.createIndexedDbSnapshotStore({ databaseName: snapshotDatabase })
      const inboxStore = backend === 'filesystem'
        ? inboxModule.createFilesystemInboxStore(fixture.fs, { root: inboxRoot })
        : inboxModule.createIndexedDbInboxStore({ databaseName: inboxDatabase })

      const snapshotPayload = JSON.parse(JSON.stringify(snapshotTemplate))
      const rawSnapshotJson = JSON.stringify(snapshotPayload).replace('"city":"杭州"', '"city" : "杭\\u5dde"')
      const snapshotWire = {
        schema_version: 1,
        payload_json: rawSnapshotJson,
        payload_sha256: snapshotValidation.snapshotPayloadSha256(rawSnapshotJson)
      }
      const savedSnapshot = await snapshotStore.save(snapshotWire, {
        server_id: snapshotPayload.server_id,
        expected: {
          trip_id: snapshotPayload.trip_id,
          trip_version_id: snapshotPayload.trip_version_id,
          version_no: snapshotPayload.version_no,
          plan_hash: snapshotPayload.plan_hash,
          city: snapshotPayload.plan.city,
          start_date: snapshotPayload.plan.start_date,
          end_date: snapshotPayload.plan.end_date,
          updated_at: fixedNow
        },
        isSessionCurrent: () => true
      })

      const imageBytes = Uint8Array.from(atob(pngBase64), character => character.charCodeAt(0))
      const imageMeta = {
        asset_id: 'd8f19ff0-e5d0-4492-8f75-5afe812cb0b3',
        sha256: inboxValidation.inboxBytesSha256(imageBytes),
        byte_size: imageBytes.byteLength,
        mime_type: 'image/png',
        pixel_width: 1,
        pixel_height: 1
      }
      const textDraft = {
        schema_version: 1,
        draft_id: 'e8f19ff0-e5d0-4492-8f75-5afe812cb0b3',
        created_at: fixedNow,
        purpose_hint: 'undecided',
        input_type: 'text',
        text: '请记住：小笼包 🥟',
        city_hint: '杭州',
        images: []
      }
      const imageDraft = {
        schema_version: 1,
        draft_id: 'f8f19ff0-e5d0-4492-8f75-5afe812cb0b3',
        created_at: fixedNow,
        purpose_hint: 'knowledge',
        input_type: 'images',
        text: null,
        city_hint: '杭州',
        images: [imageMeta]
      }
      const deletedDraft = {
        schema_version: 1,
        draft_id: '18f19ff0-e5d0-4492-8f75-5afe812cb0b3',
        created_at: fixedNow,
        purpose_hint: 'undecided',
        input_type: 'text',
        text: '删除后不能由旧备份复活',
        city_hint: null,
        images: []
      }
      const imageBlob = new Blob([imageBytes.slice().buffer as ArrayBuffer], { type: 'image/png' })
      const createdTextDraft = await inboxStore.createDraft(textDraft, new Map())
      const createdImageDraft = await inboxStore.createDraft(imageDraft, new Map([[imageMeta.asset_id, imageBlob]]))
      const createdDeletedDraft = await inboxStore.createDraft(deletedDraft, new Map())

      const rawTextDraftJson = JSON.stringify(textDraft).replace('"city_hint":"杭州"', '"city_hint" : "杭\\u5dde"')
      const rawImageDraftJson = JSON.stringify(imageDraft).replace('"city_hint":"杭州"', '"city_hint" : "杭\\u5dde"')
      const textDraftRecord = {
        ...createdTextDraft,
        wire: { ...createdTextDraft.wire, payload_json: rawTextDraftJson, payload_sha256: inboxValidation.inboxPayloadSha256(rawTextDraftJson) }
      }
      const imageDraftRecord = {
        ...createdImageDraft,
        wire: { ...createdImageDraft.wire, payload_json: rawImageDraftJson, payload_sha256: inboxValidation.inboxPayloadSha256(rawImageDraftJson) }
      }
      if (backend === 'filesystem') {
        await fixture.putText(`${inboxRoot}/${textDraft.draft_id}/draft.json`, JSON.stringify(textDraftRecord))
        await fixture.putText(`${inboxRoot}/${imageDraft.draft_id}/draft.json`, JSON.stringify(imageDraftRecord))
      } else {
        await idbPut(inboxDatabase, inboxModule.INBOX_DRAFT_STORE, textDraft.draft_id, textDraftRecord)
        await idbPut(inboxDatabase, inboxModule.INBOX_DRAFT_STORE, imageDraft.draft_id, imageDraftRecord)
      }

      const serverId = '28f19ff0-e5d0-4492-8f75-5afe812cb0b3'
      const makeSubmission = (draft: typeof textDraft, sequence: number, note: string) => {
        const manifest = {
          schema_version: 1,
          draft_id: draft.draft_id,
          server_id: serverId,
          purpose: draft.input_type === 'text' ? 'knowledge_text' : 'knowledge_images',
          created_at: draft.created_at,
          text: draft.input_type === 'text' ? draft.text : null,
          images: draft.images,
          knowledge: { city_hint: draft.city_hint, source_url: null, user_note: note },
          hotel: null
        }
        const rawManifestJson = JSON.stringify(manifest).replace('"city_hint":"杭州"', '"city_hint" : "杭\\u5dde"')
        return {
          storage_schema_version: 1,
          saved_at: `2026-10-18T10:0${sequence}:00.000Z`,
          sequence,
          server_id: serverId,
          manifest_json: rawManifestJson,
          manifest_sha256: inboxValidation.inboxPayloadSha256(rawManifestJson)
        }
      }
      const unknownSubmission = makeSubmission(textDraft, 1, '原始备注：附近有茶館 🍵')
      const rejectedSubmission = makeSubmission(imageDraft, 1, '初次提交被拒；保留历史')
      const receivedSubmission = makeSubmission(imageDraft, 2, '再次提交后电脑已接收')
      await inboxStore.saveSubmission(unknownSubmission)
      await inboxStore.saveSubmission(rejectedSubmission)
      const rejectedOutcome = {
        storage_schema_version: 1,
        saved_at: '2026-10-18T10:03:00.000Z',
        sequence: 1,
        draft_id: imageDraft.draft_id,
        server_id: serverId,
        manifest_sha256: rejectedSubmission.manifest_sha256,
        resolution: 'rejected'
      }
      await inboxStore.saveSubmissionOutcome(rejectedOutcome)
      await inboxStore.saveSubmission(receivedSubmission)
      const receipt = {
        schema_version: 1,
        receipt_id: '38f19ff0-e5d0-4492-8f75-5afe812cb0b3',
        server_id: serverId,
        draft_id: imageDraft.draft_id,
        manifest_sha256: receivedSubmission.manifest_sha256,
        purpose: 'knowledge_images',
        target_kind: 'knowledge_item',
        target_id: '48f19ff0-e5d0-4492-8f75-5afe812cb0b3',
        initial_job_id: '58f19ff0-e5d0-4492-8f75-5afe812cb0b3',
        received_at: '2026-10-18T10:04:00.000Z',
        status: 'received'
      }
      const receiptRecord = { storage_schema_version: 1, saved_at: '2026-10-18T10:04:01.000Z', receipt }
      await inboxStore.saveReceipt(receiptRecord)
      const statusRecord = {
        storage_schema_version: 1,
        saved_at: '2026-10-18T10:05:01.000Z',
        status: {
          schema_version: 1,
          receipt,
          checked_at: '2026-10-18T10:05:00.000Z',
          processing_state: 'queued',
          message: '电脑已接收，等待处理。'
        }
      }
      await inboxStore.saveStatus(statusRecord)
      const deletedRecord = {
        storage_schema_version: 1,
        saved_at: '2026-10-18T10:06:00.000Z',
        draft_id: deletedDraft.draft_id,
        deleted_at: '2026-10-18T10:06:01.000Z'
      }
      await inboxStore.deleteDraft(deletedRecord)

      const budget = backupValidation.createBackupExportBudget()
      const snapshotRows = await snapshotStore.exportAll(budget)
      const inboxRows = await inboxStore.exportAll(budget)
      const snapshotBudgetCode = await captureCode(() => snapshotStore.exportAll({ serialized_record_bytes: 64 * 1024 * 1024, item_count: 0, original_image_bytes: 0 }))
      const inboxBudgetCode = await captureCode(() => inboxStore.exportAll({ serialized_record_bytes: 64 * 1024 * 1024, item_count: 0, original_image_bytes: 0 }))
      const portableAssets = inboxRows.assets.map((asset: { draft_id: string; asset_id: string; bytes: Uint8Array }) => ({
        draft_id: asset.draft_id,
        asset_id: asset.asset_id,
        data_base64: inboxValidation.bytesToBase64(asset.bytes)
      }))
      const payload = backupValidation.assertPersonalBackupPayload({
        schema_version: 1,
        snapshots: snapshotRows,
        notebooks: { revisions: [], receipts: [] },
        inbox: { ...inboxRows, assets: portableAssets }
      })
      const envelope = backupValidation.createPersonalBackupEnvelope(payload, '68f19ff0-e5d0-4492-8f75-5afe812cb0b3', fixedNow)
      const decoded = backupValidation.parsePersonalBackupBytes(envelope.bytes)
      const decodedPng = inboxValidation.assertBase64ForImage(decoded.payload.inbox.assets[0]!.data_base64, imageMeta)
      const snapshotUnknownSchemaCode = await captureCode(() => backupValidation.assertPersonalBackupPayload({ ...payload, schema_version: 2 }))
      const orphanAssetCode = await captureCode(() => backupValidation.assertPersonalBackupPayload({
        ...payload,
        inbox: { ...payload.inbox, assets: [...payload.inbox.assets, { draft_id: '78f19ff0-e5d0-4492-8f75-5afe812cb0b3', asset_id: imageMeta.asset_id, data_base64: pngBase64 }] }
      }))

      const targetFixture = backend === 'filesystem' ? makeFilesystem() : null
      const targetTag = `${backend}-target-${crypto.randomUUID()}`
      const targetSnapshotStore = backend === 'filesystem'
        ? snapshotModule.createFilesystemSnapshotStore(targetFixture!.fs, { root: `m4-${targetTag}/snapshots` })
        : snapshotModule.createIndexedDbSnapshotStore({ databaseName: `trip-planner.m4.snapshot.${targetTag}` })
      const targetInboxStore = backend === 'filesystem'
        ? inboxModule.createFilesystemInboxStore(targetFixture!.fs, { root: `m4-${targetTag}/inbox` })
        : inboxModule.createIndexedDbInboxStore({ databaseName: `trip-planner.m4.inbox.${targetTag}` })
      const restoreAll = async () => {
        for (const record of decoded.payload.snapshots) {
          await targetSnapshotStore.restoreRecord(record, permit(backupValidation.snapshotRestoreTargetKey(record)))
        }
        const inbox = decoded.payload.inbox
        for (const record of inbox.drafts) {
          const model = JSON.parse(record.wire.payload_json)
          const assets = new Map<string, Uint8Array>()
          for (const asset of inbox.assets.filter(item => item.draft_id === model.draft_id)) {
            assets.set(asset.asset_id, inboxValidation.assertBase64ForImage(asset.data_base64, model.images.find((item: { asset_id: string }) => item.asset_id === asset.asset_id)!))
          }
          await targetInboxStore.restoreDraft(record, assets, permit(backupValidation.inboxDraftRestoreTargetKey(model.draft_id)))
        }
        for (const record of inbox.submissions) await targetInboxStore.restoreSubmission(record, permit(backupValidation.inboxSubmissionRestoreTargetKey(record)))
        for (const record of inbox.outcomes) await targetInboxStore.restoreOutcome(record, permit(backupValidation.inboxOutcomeRestoreTargetKey(record)))
        for (const record of inbox.receipts) await targetInboxStore.restoreReceipt(record, permit(backupValidation.inboxReceiptRestoreTargetKey(record)))
        for (const record of inbox.statuses) await targetInboxStore.restoreStatus(record, permit(backupValidation.inboxStatusRestoreTargetKey(record)))
        for (const record of inbox.deletions) await targetInboxStore.restoreDeletion(record, permit(backupValidation.inboxDeletionRestoreTargetKey(record)))
      }
      await restoreAll()
      await restoreAll()
      const restoredSnapshotRows = await targetSnapshotStore.exportAll()
      const restoredInboxRows = await targetInboxStore.exportAll()
      const restoredPortable = {
        snapshots: restoredSnapshotRows,
        inbox: {
          ...restoredInboxRows,
          assets: restoredInboxRows.assets.map((asset: { draft_id: string; asset_id: string; bytes: Uint8Array }) => ({
            draft_id: asset.draft_id, asset_id: asset.asset_id, data_base64: inboxValidation.bytesToBase64(asset.bytes)
          }))
        }
      }
      const sourcePortable = {
        snapshots: snapshotRows,
        inbox: { ...inboxRows, assets: portableAssets }
      }
      const draftViews = await targetInboxStore.listDrafts()
      const textView = draftViews.drafts.find((item: { draft: { draft_id: string } }) => item.draft.draft_id === textDraft.draft_id)
      const imageView = draftViews.drafts.find((item: { draft: { draft_id: string } }) => item.draft.draft_id === imageDraft.draft_id)
      const rejectedHistory = await targetInboxStore.readSubmissionOutcome(imageDraft.draft_id, serverId, rejectedSubmission.manifest_sha256)
      const tombstoneRestoreRejected = await captureCode(() => targetInboxStore.restoreDraft(
        createdDeletedDraft,
        new Map(),
        permit(backupValidation.inboxDraftRestoreTargetKey(deletedDraft.draft_id))
      ))
      const deletedDraftStillAbsent = await targetInboxStore.readDraft(deletedDraft.draft_id) === null
      const envelopeRoundTripImageHash = inboxValidation.inboxBytesSha256(decodedPng) === imageMeta.sha256
      decodedPng.fill(0)

      const snapshotFileName = (record: any) => {
        const model = JSON.parse(record.wire.payload_json)
        return `v${model.version_no}-${model.trip_version_id}-${record.wire.payload_sha256}.json`
      }
      const snapshotKey = (record: any) => {
        const model = JSON.parse(record.wire.payload_json)
        return `${model.server_id}/${model.trip_id}/${model.trip_version_id}/${record.wire.payload_sha256}`
      }
      const checkSnapshotExportFailures = async () => {
        if (backend === 'filesystem') {
          const unknownFs = makeFilesystem()
          await unknownFs.putText(`${snapshotRoot}/${snapshotPayload.server_id}/${snapshotPayload.trip_id}/${snapshotFileName(savedSnapshot)}`,
            JSON.stringify({ ...savedSnapshot, storage_schema_version: 2 }))
          const unknownStore = snapshotModule.createFilesystemSnapshotStore(unknownFs.fs, { root: snapshotRoot })
          const unknown = await captureCode(() => unknownStore.exportAll())
          const orphanFs = makeFilesystem()
          await orphanFs.putText(`${snapshotRoot}/${snapshotPayload.server_id}/${snapshotPayload.trip_id}/orphan.json`, JSON.stringify(savedSnapshot))
          const orphanStore = snapshotModule.createFilesystemSnapshotStore(orphanFs.fs, { root: snapshotRoot })
          const orphan = await captureCode(() => orphanStore.exportAll())
          return { unknown: unknown !== null, orphan: orphan !== null }
        }
        const unknownName = `trip-planner.m4.snapshot.unknown-${crypto.randomUUID()}`
        const unknownStore = snapshotModule.createIndexedDbSnapshotStore({ databaseName: unknownName })
        await unknownStore.exportAll()
        await idbPut(unknownName, snapshotModule.SNAPSHOT_OBJECT_STORE, snapshotKey(savedSnapshot), { ...savedSnapshot, storage_schema_version: 2 })
        const unknown = await captureCode(() => unknownStore.exportAll())
        const orphanName = `trip-planner.m4.snapshot.orphan-${crypto.randomUUID()}`
        const orphanStore = snapshotModule.createIndexedDbSnapshotStore({ databaseName: orphanName })
        await orphanStore.exportAll()
        await idbPut(orphanName, snapshotModule.SNAPSHOT_OBJECT_STORE, 'orphan-index', savedSnapshot)
        const orphan = await captureCode(() => orphanStore.exportAll())
        return { unknown: unknown !== null, orphan: orphan !== null }
      }
      const checkInboxExportFailures = async () => {
        if (backend === 'filesystem') {
          const unknownFs = makeFilesystem()
          await unknownFs.putText(`${inboxRoot}/${textDraft.draft_id}/draft.json`, JSON.stringify({ ...textDraftRecord, storage_schema_version: 2 }))
          const unknownStore = inboxModule.createFilesystemInboxStore(unknownFs.fs, { root: inboxRoot })
          const unknown = await captureCode(() => unknownStore.exportAll())
          const orphanFs = makeFilesystem()
          await orphanFs.putText(`${inboxRoot}/${imageDraft.draft_id}/draft.json`, JSON.stringify(imageDraftRecord))
          const orphanStore = inboxModule.createFilesystemInboxStore(orphanFs.fs, { root: inboxRoot })
          const orphan = await captureCode(() => orphanStore.exportAll())
          return { unknown: unknown !== null, orphan: orphan !== null }
        }
        const unknownName = `trip-planner.m4.inbox.unknown-${crypto.randomUUID()}`
        const unknownStore = inboxModule.createIndexedDbInboxStore({ databaseName: unknownName })
        await unknownStore.exportAll()
        await idbPut(unknownName, inboxModule.INBOX_DRAFT_STORE, textDraft.draft_id, { ...textDraftRecord, storage_schema_version: 2 })
        const unknown = await captureCode(() => unknownStore.exportAll())
        const orphanName = `trip-planner.m4.inbox.orphan-${crypto.randomUUID()}`
        const orphanStore = inboxModule.createIndexedDbInboxStore({ databaseName: orphanName })
        await orphanStore.exportAll()
        await idbPut(orphanName, inboxModule.INBOX_DRAFT_STORE, imageDraft.draft_id, imageDraftRecord)
        const orphan = await captureCode(() => orphanStore.exportAll())
        return { unknown: unknown !== null, orphan: orphan !== null }
      }
      const exportFailures = {
        snapshot: await checkSnapshotExportFailures(),
        inbox: await checkInboxExportFailures()
      }
      const portableImageBytes = inboxRows.assets[0]!.bytes
      const imageBytesExact = canonical(portableImageBytes) === canonical(imageBytes) &&
        inboxValidation.inboxBytesSha256(portableImageBytes) === imageMeta.sha256
      const manifestRows = inboxRows.submissions
      const rawStringsPreserved = snapshotRows[0]!.wire.payload_json === rawSnapshotJson &&
        inboxRows.drafts.some((record: any) => record.wire.payload_json === rawTextDraftJson) &&
        inboxRows.drafts.some((record: any) => record.wire.payload_json === rawImageDraftJson) &&
        manifestRows.some((record: any) => record.manifest_json === unknownSubmission.manifest_json) &&
        manifestRows.some((record: any) => record.manifest_json === rejectedSubmission.manifest_json) &&
        manifestRows.some((record: any) => record.manifest_json === receivedSubmission.manifest_json)
      const emptyFixture = makeFilesystem()
      const emptySnapshot = await snapshotModule.createFilesystemSnapshotStore(emptyFixture.fs, { root: 'missing/snapshot' }).exportAll()
      const emptyInbox = await inboxModule.createFilesystemInboxStore(emptyFixture.fs, { root: 'missing/inbox' }).exportAll()
      const missingNativeRootsWereReadOnly = emptySnapshot.length === 0 && emptyInbox.drafts.length === 0 && emptyFixture.entryCount() === 0

      return {
        backend,
        budgetItemCount: budget.item_count,
        budgetHasImageBytes: budget.original_image_bytes === imageMeta.byte_size,
        snapshotBudgetRejected: ['file_too_large', 'limit_exceeded'].includes(snapshotBudgetCode ?? ''),
        inboxBudgetRejected: ['file_too_large', 'limit_exceeded'].includes(inboxBudgetCode ?? ''),
        rawStringsPreserved,
        payloadCodecRoundTripExact: canonical(decoded.payload) === canonical(payload),
        originalPngBytesAndHashExact: imageBytesExact,
        envelopeRoundTripImageHash,
        payloadFutureSchemaRejected: snapshotUnknownSchemaCode === 'unsupported_schema',
        orphanAssetRejected: orphanAssetCode === 'orphan_record',
        restoreIdempotentExact: canonical(restoredPortable) === canonical(sourcePortable),
        unknownIntentRemainsUnconfirmed: textView?.delivery === 'unconfirmed',
        imageReceiptMarksReceived: imageView?.delivery === 'received',
        earlierRejectedOutcomeRetained: rejectedHistory?.resolution === 'rejected' && rejectedHistory.sequence === 1,
        laterReceiptCoexists: inboxRows.receipts.length === 1 && inboxRows.receipts[0]!.receipt.manifest_sha256 === receivedSubmission.manifest_sha256,
        tombstoneExportedWithoutDraft: inboxRows.deletions.some(item => item.draft_id === deletedDraft.draft_id) &&
          !inboxRows.drafts.some((item: any) => JSON.parse(item.wire.payload_json).draft_id === deletedDraft.draft_id),
        tombstoneRestoreRejected: tombstoneRestoreRejected !== null,
        deletedDraftStillAbsent,
        exportFailures,
        missingNativeRootsWereReadOnly,
        nativeRepair: backend === 'filesystem' ? await runNativeRepairChecks(savedSnapshot, textDraftRecord) : null
      }
    }

    return {
      filesystem: await runBackend('filesystem'),
      indexeddb: await runBackend('indexeddb')
    }
  }, { snapshotTemplate: makeSnapshot(), pngBase64 })

  for (const backend of [result.filesystem, result.indexeddb]) {
    expect(backend.budgetItemCount).toBeGreaterThan(1)
    expect(backend.budgetHasImageBytes).toBe(true)
    expect(backend.snapshotBudgetRejected).toBe(true)
    expect(backend.inboxBudgetRejected).toBe(true)
    expect(backend.rawStringsPreserved).toBe(true)
    expect(backend.payloadCodecRoundTripExact).toBe(true)
    expect(backend.originalPngBytesAndHashExact).toBe(true)
    expect(backend.envelopeRoundTripImageHash).toBe(true)
    expect(backend.payloadFutureSchemaRejected).toBe(true)
    expect(backend.orphanAssetRejected).toBe(true)
    expect(backend.restoreIdempotentExact).toBe(true)
    expect(backend.unknownIntentRemainsUnconfirmed).toBe(true)
    expect(backend.imageReceiptMarksReceived).toBe(true)
    expect(backend.earlierRejectedOutcomeRetained).toBe(true)
    expect(backend.laterReceiptCoexists).toBe(true)
    expect(backend.tombstoneExportedWithoutDraft).toBe(true)
    expect(backend.tombstoneRestoreRejected).toBe(true)
    expect(backend.deletedDraftStillAbsent).toBe(true)
    expect(backend.exportFailures.snapshot).toEqual({ unknown: true, orphan: true })
    expect(backend.exportFailures.inbox).toEqual({ unknown: true, orphan: true })
    expect(backend.missingNativeRootsWereReadOnly).toBe(true)
  }

  expect(result.filesystem.nativeRepair).toEqual({
    snapshotHalfWriteRepaired: true,
    differentSnapshotRejected: true,
    differentSnapshotPreserved: true,
    futureSnapshotRejected: true,
    futureSnapshotPreserved: true,
    inboxHalfWriteRepaired: true,
    differentDraftRejected: true,
    differentDraftPreserved: true,
    futureDraftRejected: true,
    futureDraftPreserved: true,
    oversizedRejected: true,
    oversizedPreserved: true,
    unreadableRejected: true,
    unreadablePreserved: true
  })
})
