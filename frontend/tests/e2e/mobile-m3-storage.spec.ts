import { expect, test } from '@playwright/test'

const pngBase64 = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII='

function makePersistentFilesystemFixture() {
  const databaseName = 'trip-planner.mobile.inbox.native-fixture.v1'
  const objectStoreName = 'files'
  let failWriteContaining: string | null = null
  const open = () => new Promise<IDBDatabase>((resolve, reject) => {
    const request = indexedDB.open(databaseName, 1)
    request.onupgradeneeded = () => request.result.createObjectStore(objectStoreName)
    request.onsuccess = () => resolve(request.result)
    request.onerror = () => reject(request.error)
  })
  const readEntry = async (path: string) => {
    const database = await open()
    return new Promise<{ type: string; bytes: Uint8Array } | undefined>((resolve, reject) => {
      const transaction = database.transaction(objectStoreName, 'readonly')
      const request = transaction.objectStore(objectStoreName).get(path)
      request.onsuccess = () => resolve(request.result)
      request.onerror = () => reject(request.error)
    })
  }
  const putEntry = async (path: string, value: { type: string; bytes: Uint8Array }) => {
    const database = await open()
    return new Promise<void>((resolve, reject) => {
      const transaction = database.transaction(objectStoreName, 'readwrite')
      transaction.objectStore(objectStoreName).put(value, path)
      transaction.oncomplete = () => resolve()
      transaction.onerror = () => reject(transaction.error)
      transaction.onabort = () => reject(transaction.error)
    })
  }
  const removeEntry = async (path: string) => {
    const database = await open()
    return new Promise<void>((resolve, reject) => {
      const transaction = database.transaction(objectStoreName, 'readwrite')
      transaction.objectStore(objectStoreName).delete(path)
      transaction.oncomplete = () => resolve()
      transaction.onerror = () => reject(transaction.error)
      transaction.onabort = () => reject(transaction.error)
    })
  }
  const listEntries = async (path: string) => {
    const database = await open()
    return new Promise<Array<[string, { type: string; bytes: Uint8Array }]>>((resolve, reject) => {
      const transaction = database.transaction(objectStoreName, 'readonly')
      const entries: Array<[string, { type: string; bytes: Uint8Array }]> = []
      const request = transaction.objectStore(objectStoreName).openCursor()
      request.onsuccess = () => {
        const cursor = request.result
        if (!cursor) return
        const key = String(cursor.key)
        if (key.startsWith(`${path}/`)) entries.push([key, cursor.value as { type: string; bytes: Uint8Array }])
        cursor.continue()
      }
      request.onerror = () => reject(request.error)
      transaction.oncomplete = () => resolve(entries)
      transaction.onerror = () => reject(transaction.error)
    })
  }
  const parentPaths = (path: string) => {
    const parts = path.split('/')
    const result: string[] = []
    for (let index = 1; index < parts.length; index += 1) result.push(parts.slice(0, index).join('/'))
    return result
  }
  return {
    failNextWriteContaining(value: string) { failWriteContaining = value },
    async stat({ path }: { path: string }) {
      const entry = await readEntry(path)
      if (!entry) throw new Error('file not found')
      return { type: entry.type, size: entry.bytes.byteLength }
    },
    async mkdir({ path, recursive }: { path: string; recursive?: boolean }) {
      for (const parent of recursive ? [...parentPaths(path), path] : [path]) {
        if (!await readEntry(parent)) await putEntry(parent, { type: 'directory', bytes: new Uint8Array() })
      }
    },
    async readdir({ path }: { path: string }) {
      const entries = await listEntries(path)
      const immediate = new Map<string, string>()
      for (const [key, value] of entries) {
        const rest = key.slice(path.length + 1)
        const name = rest.split('/')[0]!
        if (!immediate.has(name)) immediate.set(name, rest.includes('/') ? 'directory' : value.type)
      }
      return { files: [...immediate].map(([name, type]) => ({ name, type })) }
    },
    async writeFile({ path, data, encoding }: { path: string; data: string; encoding?: string }) {
      if (failWriteContaining && path.includes(failWriteContaining)) {
        failWriteContaining = null
        throw new Error('fixture write failure')
      }
      const bytes = encoding === 'utf8' ? new TextEncoder().encode(data) : Uint8Array.from(atob(data), character => character.charCodeAt(0))
      await putEntry(path, { type: 'file', bytes })
    },
    async readFile({ path, encoding }: { path: string; encoding?: string }) {
      const entry = await readEntry(path)
      if (!entry || entry.type !== 'file') throw new Error('file not found')
      const binary = [...entry.bytes].map(byte => String.fromCharCode(byte)).join('')
      return { data: encoding === 'utf8' ? new TextDecoder().decode(entry.bytes) : btoa(binary) }
    },
    async rename({ from, to }: { from: string; to: string }) {
      const source = await readEntry(from)
      if (!source) throw new Error('file not found')
      // Deliberately mirrors the dependency's replace-target behavior.
      await removeEntry(to)
      await putEntry(to, source)
      await removeEntry(from)
    },
    async deleteFile({ path }: { path: string }) { await removeEntry(path) },
    async rmdir({ path, recursive }: { path: string; recursive?: boolean }) {
      const entries = await listEntries(path)
      if (entries.length && !recursive) throw new Error('directory not empty')
      for (const [key] of entries) await removeEntry(key)
      await removeEntry(path)
    }
  }
}

test('M3 local original bytes persist in IndexedDB and private-files adapter across a fresh page', async ({ page, context }) => {
  await context.addInitScript({ content: `window.__makeM3PersistentFilesystemFixture = ${makePersistentFilesystemFixture.toString()}` })
  await page.route('**/api/**', route => route.abort())
  await page.goto('/mobile')

  const saved = await page.evaluate(async png => {
    const validation = await import(`${window.location.origin}/src/mobile/inbox-validation.ts`)
    const storeModule = await import(`${window.location.origin}/src/mobile/inbox-store.ts`)
    const bytes = Uint8Array.from(atob(png), character => character.charCodeAt(0))
    const now = '2026-10-18T10:00:00.000Z'
    const makeDraft = (draftId: string, assetId: string) => {
      const image = {
        asset_id: assetId,
        sha256: validation.inboxBytesSha256(bytes),
        byte_size: bytes.byteLength,
        mime_type: 'image/png' as const,
        pixel_width: 1,
        pixel_height: 1
      }
      return {
        schema_version: 1 as const,
        draft_id: draftId,
        created_at: now,
        purpose_hint: 'knowledge' as const,
        input_type: 'images' as const,
        text: null,
        city_hint: '杭州',
        images: [image]
      }
    }
    const makeBlob = () => {
      const copied = bytes.slice()
      return new Blob([copied.buffer as ArrayBuffer], { type: 'image/png' })
    }
    const idbId = '2b5b6801-a49e-4db5-b3a4-a1f564ade301'
    const idbAssetId = '3b5b6801-a49e-4db5-b3a4-a1f564ade301'
    const fsId = '4b5b6801-a49e-4db5-b3a4-a1f564ade301'
    const fsAssetId = '5b5b6801-a49e-4db5-b3a4-a1f564ade301'

    const idb = storeModule.createIndexedDbInboxStore({ databaseName: 'trip-planner.mobile.inbox.m3-storage-test.v1' })
    const idbDraft = makeDraft(idbId, idbAssetId)
    await idb.createDraft(idbDraft, new Map([[idbAssetId, makeBlob()]]))

    const filesystem = await makePersistentFilesystemFixture()
    const native = storeModule.createFilesystemInboxStore(filesystem, { root: 'm3-test-inbox/v1' })
    const nativeDraft = makeDraft(fsId, fsAssetId)
    await native.createDraft(nativeDraft, new Map([[fsAssetId, makeBlob()]]))
    return { idbId, idbAssetId, fsId, fsAssetId, expectedBase64: png }

    async function makePersistentFilesystemFixture() {
      const databaseName = 'trip-planner.mobile.inbox.native-fixture.v1'
      const objectStoreName = 'files'
      const open = () => new Promise<IDBDatabase>((resolve, reject) => {
        const request = indexedDB.open(databaseName, 1)
        request.onupgradeneeded = () => request.result.createObjectStore(objectStoreName)
        request.onsuccess = () => resolve(request.result)
        request.onerror = () => reject(request.error)
      })
      const readEntry = async (path: string) => {
        const database = await open()
        return new Promise<{ type: string; bytes: Uint8Array } | undefined>((resolve, reject) => {
          const transaction = database.transaction(objectStoreName, 'readonly')
          const request = transaction.objectStore(objectStoreName).get(path)
          request.onsuccess = () => resolve(request.result)
          request.onerror = () => reject(request.error)
        })
      }
      const putEntry = async (path: string, value: { type: string; bytes: Uint8Array }) => {
        const database = await open()
        return new Promise<void>((resolve, reject) => {
          const transaction = database.transaction(objectStoreName, 'readwrite')
          transaction.objectStore(objectStoreName).put(value, path)
          transaction.oncomplete = () => resolve()
          transaction.onerror = () => reject(transaction.error)
          transaction.onabort = () => reject(transaction.error)
        })
      }
      const removeEntry = async (path: string) => {
        const database = await open()
        return new Promise<void>((resolve, reject) => {
          const transaction = database.transaction(objectStoreName, 'readwrite')
          transaction.objectStore(objectStoreName).delete(path)
          transaction.oncomplete = () => resolve()
          transaction.onerror = () => reject(transaction.error)
          transaction.onabort = () => reject(transaction.error)
        })
      }
      const listEntries = async (path: string) => {
        const database = await open()
        return new Promise<Array<[string, { type: string; bytes: Uint8Array }]>>((resolve, reject) => {
          const transaction = database.transaction(objectStoreName, 'readonly')
          const entries: Array<[string, { type: string; bytes: Uint8Array }]> = []
          const request = transaction.objectStore(objectStoreName).openCursor()
          request.onsuccess = () => {
            const cursor = request.result
            if (!cursor) return
            const key = String(cursor.key)
            if (key.startsWith(`${path}/`)) entries.push([key, cursor.value as { type: string; bytes: Uint8Array }])
            cursor.continue()
          }
          request.onerror = () => reject(request.error)
          transaction.oncomplete = () => resolve(entries)
          transaction.onerror = () => reject(transaction.error)
        })
      }
      const parentPaths = (path: string) => {
        const parts = path.split('/')
        const result: string[] = []
        for (let index = 1; index < parts.length; index += 1) result.push(parts.slice(0, index).join('/'))
        return result
      }
      return {
        async stat({ path }: { path: string }) {
          const entry = await readEntry(path)
          if (!entry) throw new Error('file not found')
          return { type: entry.type, size: entry.bytes.byteLength }
        },
        async mkdir({ path, recursive }: { path: string; recursive?: boolean }) {
          for (const parent of recursive ? [...parentPaths(path), path] : [path]) {
            if (!await readEntry(parent)) await putEntry(parent, { type: 'directory', bytes: new Uint8Array() })
          }
        },
        async readdir({ path }: { path: string }) {
          const entries = await listEntries(path)
          const immediate = new Map<string, string>()
          for (const [key, value] of entries) {
            const rest = key.slice(path.length + 1)
            const name = rest.split('/')[0]!
            if (!immediate.has(name)) immediate.set(name, rest.includes('/') ? 'directory' : value.type)
          }
          return { files: [...immediate].map(([name, type]) => ({ name, type })) }
        },
        async writeFile({ path, data, encoding }: { path: string; data: string; encoding?: string }) {
          const bytes = encoding === 'utf8'
            ? new TextEncoder().encode(data)
            : Uint8Array.from(atob(data), character => character.charCodeAt(0))
          await putEntry(path, { type: 'file', bytes })
        },
        async readFile({ path, encoding }: { path: string; encoding?: string }) {
          const entry = await readEntry(path)
          if (!entry || entry.type !== 'file') throw new Error('file not found')
          const binary = [...entry.bytes].map(byte => String.fromCharCode(byte)).join('')
          return { data: encoding === 'utf8' ? new TextDecoder().decode(entry.bytes) : btoa(binary) }
        },
        async rename({ from, to }: { from: string; to: string }) {
          const source = await readEntry(from)
          if (!source) throw new Error('file not found')
          // Deliberately mirrors the dependency's replace-target behavior.
          await removeEntry(to)
          await putEntry(to, source)
          await removeEntry(from)
        },
        async deleteFile({ path }: { path: string }) { await removeEntry(path) },
        async rmdir({ path, recursive }: { path: string; recursive?: boolean }) {
          const entries = await listEntries(path)
          if (entries.length && !recursive) throw new Error('directory not empty')
          for (const [key] of entries) await removeEntry(key)
          await removeEntry(path)
        }
      }
    }
  }, pngBase64)

  const freshPage = await context.newPage()
  await freshPage.route('**/api/**', route => route.abort())
  await freshPage.goto('/mobile')
  const reopened = await freshPage.evaluate(async ids => {
    const module = await import(`${window.location.origin}/src/mobile/inbox-store.ts`)
    const idb = module.createIndexedDbInboxStore({ databaseName: 'trip-planner.mobile.inbox.m3-storage-test.v1' })
    const filesystem = await makePersistentFilesystemFixture()
    const native = module.createFilesystemInboxStore(filesystem, { root: 'm3-test-inbox/v1' })
    const idbRecord = await idb.readDraft(ids.idbId)
    const nativeRecord = await native.readDraft(ids.fsId)
    const idbBytes = await idb.readDraftImageBytes(ids.idbId, ids.idbAssetId)
    const nativeBytes = await native.readDraftImageBytes(ids.fsId, ids.fsAssetId)
    const encode = (bytes: Uint8Array) => btoa([...bytes].map(byte => String.fromCharCode(byte)).join(''))
    return {
      idbRecord,
      nativeRecord,
      idbImage: encode(idbBytes),
      nativeImage: encode(nativeBytes),
      idbList: await idb.listDrafts(),
      nativeList: await native.listDrafts()
    }

    async function makePersistentFilesystemFixture() {
      const databaseName = 'trip-planner.mobile.inbox.native-fixture.v1'
      const objectStoreName = 'files'
      const open = () => new Promise<IDBDatabase>((resolve, reject) => {
        const request = indexedDB.open(databaseName, 1)
        request.onupgradeneeded = () => request.result.createObjectStore(objectStoreName)
        request.onsuccess = () => resolve(request.result)
        request.onerror = () => reject(request.error)
      })
      const readEntry = async (path: string) => {
        const database = await open()
        return new Promise<{ type: string; bytes: Uint8Array } | undefined>((resolve, reject) => {
          const transaction = database.transaction(objectStoreName, 'readonly')
          const request = transaction.objectStore(objectStoreName).get(path)
          request.onsuccess = () => resolve(request.result)
          request.onerror = () => reject(request.error)
        })
      }
      const putEntry = async (path: string, value: { type: string; bytes: Uint8Array }) => {
        const database = await open()
        return new Promise<void>((resolve, reject) => {
          const transaction = database.transaction(objectStoreName, 'readwrite')
          transaction.objectStore(objectStoreName).put(value, path)
          transaction.oncomplete = () => resolve()
          transaction.onerror = () => reject(transaction.error)
          transaction.onabort = () => reject(transaction.error)
        })
      }
      const removeEntry = async (path: string) => {
        const database = await open()
        return new Promise<void>((resolve, reject) => {
          const transaction = database.transaction(objectStoreName, 'readwrite')
          transaction.objectStore(objectStoreName).delete(path)
          transaction.oncomplete = () => resolve()
          transaction.onerror = () => reject(transaction.error)
          transaction.onabort = () => reject(transaction.error)
        })
      }
      const listEntries = async (path: string) => {
        const database = await open()
        return new Promise<Array<[string, { type: string; bytes: Uint8Array }]>>((resolve, reject) => {
          const transaction = database.transaction(objectStoreName, 'readonly')
          const entries: Array<[string, { type: string; bytes: Uint8Array }]> = []
          const request = transaction.objectStore(objectStoreName).openCursor()
          request.onsuccess = () => {
            const cursor = request.result
            if (!cursor) return
            const key = String(cursor.key)
            if (key.startsWith(`${path}/`)) entries.push([key, cursor.value as { type: string; bytes: Uint8Array }])
            cursor.continue()
          }
          request.onerror = () => reject(request.error)
          transaction.oncomplete = () => resolve(entries)
          transaction.onerror = () => reject(transaction.error)
        })
      }
      const parentPaths = (path: string) => {
        const parts = path.split('/')
        const result: string[] = []
        for (let index = 1; index < parts.length; index += 1) result.push(parts.slice(0, index).join('/'))
        return result
      }
      return {
        async stat({ path }: { path: string }) {
          const entry = await readEntry(path)
          if (!entry) throw new Error('file not found')
          return { type: entry.type, size: entry.bytes.byteLength }
        },
        async mkdir({ path, recursive }: { path: string; recursive?: boolean }) {
          for (const parent of recursive ? [...parentPaths(path), path] : [path]) {
            if (!await readEntry(parent)) await putEntry(parent, { type: 'directory', bytes: new Uint8Array() })
          }
        },
        async readdir({ path }: { path: string }) {
          const entries = await listEntries(path)
          const immediate = new Map<string, string>()
          for (const [key, value] of entries) {
            const rest = key.slice(path.length + 1)
            const name = rest.split('/')[0]!
            if (!immediate.has(name)) immediate.set(name, rest.includes('/') ? 'directory' : value.type)
          }
          return { files: [...immediate].map(([name, type]) => ({ name, type })) }
        },
        async writeFile({ path, data, encoding }: { path: string; data: string; encoding?: string }) {
          const bytes = encoding === 'utf8' ? new TextEncoder().encode(data) : Uint8Array.from(atob(data), character => character.charCodeAt(0))
          await putEntry(path, { type: 'file', bytes })
        },
        async readFile({ path, encoding }: { path: string; encoding?: string }) {
          const entry = await readEntry(path)
          if (!entry || entry.type !== 'file') throw new Error('file not found')
          const binary = [...entry.bytes].map(byte => String.fromCharCode(byte)).join('')
          return { data: encoding === 'utf8' ? new TextDecoder().decode(entry.bytes) : btoa(binary) }
        },
        async rename({ from, to }: { from: string; to: string }) {
          const source = await readEntry(from)
          if (!source) throw new Error('file not found')
          await removeEntry(to)
          await putEntry(to, source)
          await removeEntry(from)
        },
        async deleteFile({ path }: { path: string }) { await removeEntry(path) },
        async rmdir({ path, recursive }: { path: string; recursive?: boolean }) {
          const entries = await listEntries(path)
          if (entries.length && !recursive) throw new Error('directory not empty')
          for (const [key] of entries) await removeEntry(key)
          await removeEntry(path)
        }
      }
    }
  }, saved)

  expect(reopened.idbRecord && reopened.nativeRecord).toBeTruthy()
  expect(reopened.idbImage).toBe(saved.expectedBase64)
  expect(reopened.nativeImage).toBe(saved.expectedBase64)
  expect(reopened.idbList).toMatchObject({ invalid_count: 0, drafts: [{ delivery: 'local', read_only: false }] })
  expect(reopened.nativeList).toMatchObject({ invalid_count: 0, drafts: [{ delivery: 'local', read_only: false }] })
  await freshPage.close()
})

test('native interrupted multi-image save removes only this attempt and later drafts remain writable', async ({ page, context }) => {
  await context.addInitScript({ content: `window.__makeM3PersistentFilesystemFixture = ${makePersistentFilesystemFixture.toString()}` })
  await page.route('**/api/**', route => route.abort())
  await page.goto('/mobile')
  const result = await page.evaluate(async png => {
    const validation = await import(`${window.location.origin}/src/mobile/inbox-validation.ts`)
    const storeModule = await import(`${window.location.origin}/src/mobile/inbox-store.ts`)
    const bytes = Uint8Array.from(atob(png), character => character.charCodeAt(0))
    const blob = () => new Blob([bytes.slice().buffer as ArrayBuffer], { type: 'image/png' })
    const makeMeta = (assetId: string) => ({ asset_id: assetId, sha256: validation.inboxBytesSha256(bytes), byte_size: bytes.byteLength, mime_type: 'image/png' as const, pixel_width: 1, pixel_height: 1 })
    const failedId = '6b5b6801-a49e-4db5-b3a4-a1f564ade301'
    const firstAssetId = '7b5b6801-a49e-4db5-b3a4-a1f564ade301'
    const secondAssetId = '8b5b6801-a49e-4db5-b3a4-a1f564ade301'
    const retryId = '9b5b6801-a49e-4db5-b3a4-a1f564ade301'
    const retryAssetId = 'ab5b6801-a49e-4db5-b3a4-a1f564ade301'
    const filesystem = await (window as any).__makeM3PersistentFilesystemFixture()
    const store = storeModule.createFilesystemInboxStore(filesystem, { root: 'm3-failure-inbox/v1' })
    const failedDraft = {
      schema_version: 1 as const, draft_id: failedId, created_at: '2026-10-18T10:00:00.000Z', purpose_hint: 'undecided' as const,
      input_type: 'images' as const, text: null, city_hint: null, images: [makeMeta(firstAssetId), makeMeta(secondAssetId)]
    }
    filesystem.failNextWriteContaining(secondAssetId)
    let failureCode = ''
    try { await store.createDraft(failedDraft, new Map([[firstAssetId, blob()], [secondAssetId, blob()]])) }
    catch (error) { failureCode = (error as { code?: string }).code || '' }
    const afterFailure = await store.listDrafts()

    const retryDraft = {
      schema_version: 1 as const, draft_id: retryId, created_at: '2026-10-18T10:01:00.000Z', purpose_hint: 'undecided' as const,
      input_type: 'images' as const, text: null, city_hint: null, images: [makeMeta(retryAssetId)]
    }
    const saved = await store.createDraft(retryDraft, new Map([[retryAssetId, blob()]]))
    const finalScan = await store.listDrafts()
    return { failureCode, afterFailure, saved, finalScan }
  }, pngBase64)

  expect(result.failureCode).toBe('storage_write_failed')
  expect(result.afterFailure).toMatchObject({ invalid_count: 0, drafts: [] })
  expect(result.saved.wire.payload_sha256).toHaveLength(64)
  expect(result.finalScan).toMatchObject({ invalid_count: 0, drafts: [{ delivery: 'local', read_only: false }] })
})

test('lost receive response is recovered from the durable receipt without creating a second job', async ({ page, context }) => {
  const serverId = 'bb5b6801-a49e-4db5-b3a4-a1f564ade301'
  const mock = { receipt: null as null | Record<string, unknown>, posts: [] as Array<Record<string, unknown>>, jobsCreated: 0, optionsReads: 0 }
  await context.exposeBinding('__m3InboxMock', async (_source, operation: string, payload?: any) => {
    if (operation === 'options') {
      mock.optionsReads += 1
      return {
        schema_version: 1,
        server_id: serverId,
        knowledge_images_enabled: true,
        hotel_images_enabled: false,
        knowledge_limits: { max_count: 4, max_bytes: 10 * 1024 * 1024, max_pixels: 25_000_000, max_total_bytes: 16 * 1024 * 1024 },
        hotel_limits: { max_count: 3, max_bytes: 10 * 1024 * 1024, max_pixels: 25_000_000, max_total_bytes: 16 * 1024 * 1024 },
        hotel_targets: []
      }
    }
    if (operation === 'receipt') {
      if (!mock.receipt) return { status: 404 }
      return { status: 200, receipt: mock.receipt }
    }
    if (operation === 'submit') {
      mock.posts.push(payload.request)
      const manifest = JSON.parse(payload.request.manifest_json)
      if (!mock.receipt) {
        mock.jobsCreated += 1
        mock.receipt = {
          schema_version: 1,
          receipt_id: 'cb5b6801-a49e-4db5-b3a4-a1f564ade301',
          server_id: serverId,
          draft_id: payload.draftId,
          manifest_sha256: payload.request.manifest_sha256,
          purpose: manifest.purpose,
          target_kind: 'knowledge_item',
          target_id: 'db5b6801-a49e-4db5-b3a4-a1f564ade301',
          initial_job_id: 'eb5b6801-a49e-4db5-b3a4-a1f564ade301',
          received_at: '2026-10-18T10:02:00.000Z',
          status: 'received'
        }
        // The server committed once; the response is lost after the transaction.
        throw new Error('connection closed after server commit')
      }
      return { status: 200, receipt: mock.receipt }
    }
    throw new Error(`unexpected mock operation: ${operation}`)
  })
  await page.route('**/api/**', route => route.abort())
  await page.goto('/mobile')
  const first = await page.evaluate(async serverIdValue => {
    const storeModule = await import(`${window.location.origin}/src/mobile/inbox-store.ts`)
    const serviceModule = await import(`${window.location.origin}/src/mobile/inbox-service.ts`)
    const httpModule = await import(`${window.location.origin}/src/mobile/http.ts`)
    const databaseName = 'trip-planner.mobile.inbox.m3-idempotent-test.v1'
    const store = storeModule.createIndexedDbInboxStore({ databaseName })
    const connection = {
      server_id: serverIdValue,
      isSessionCurrent: () => true,
      getOptions: () => (window as any).__m3InboxMock('options'),
      async getReceipt(draftId: string) {
        const result = await (window as any).__m3InboxMock('receipt', { draftId })
        if (result.status === 404) throw new httpModule.MobileApiError('not found', 404, 'mobile_inbox_not_found')
        return result.receipt
      },
      async submitDraft(draftId: string, request: unknown) {
        const result = await (window as any).__m3InboxMock('submit', { draftId, request })
        if (result.status !== 200) throw new Error('unexpected receipt response')
        return result.receipt
      },
      getStatus: async () => { throw new Error('not used by this test') }
    }
    const service = serviceModule.createInboxService({
      store,
      withConnectedInbox: async work => work(connection)
    })
    const draft = await service.createTextDraft({ text: '周末行程原文', purpose_hint: 'knowledge', city_hint: '杭州' })
    const selection = { purpose: 'knowledge_text' as const, knowledge: { city_hint: '杭州', source_url: null, user_note: null } }
    const result = await service.submitDraft(draft.draft.draft_id, selection)
    return { draftId: draft.draft.draft_id, result, selection }
  }, serverId)

  const freshPage = await context.newPage()
  await freshPage.route('**/api/**', route => route.abort())
  await freshPage.goto('/mobile')
  const reopened = await freshPage.evaluate(async values => {
    const storeModule = await import(`${window.location.origin}/src/mobile/inbox-store.ts`)
    const serviceModule = await import(`${window.location.origin}/src/mobile/inbox-service.ts`)
    const httpModule = await import(`${window.location.origin}/src/mobile/http.ts`)
    const store = storeModule.createIndexedDbInboxStore({ databaseName: 'trip-planner.mobile.inbox.m3-idempotent-test.v1' })
    const connection = {
      server_id: values.serverId,
      isSessionCurrent: () => true,
      getOptions: () => (window as any).__m3InboxMock('options'),
      async getReceipt(draftId: string) {
        const result = await (window as any).__m3InboxMock('receipt', { draftId })
        if (result.status === 404) throw new httpModule.MobileApiError('not found', 404, 'mobile_inbox_not_found')
        return result.receipt
      },
      async submitDraft(draftId: string, request: unknown) {
        const result = await (window as any).__m3InboxMock('submit', { draftId, request })
        if (result.status !== 200) throw new Error('unexpected receipt response')
        return result.receipt
      },
      getStatus: async () => { throw new Error('not used by this test') }
    }
    const service = serviceModule.createInboxService({ store, withConnectedInbox: async work => work(connection) })
    const view = await service.readDraft(values.draftId)
    const repeated = await service.submitDraft(values.draftId, values.selection)
    return { view, repeated }
  }, { draftId: first.draftId, selection: first.selection, serverId })

  expect(first.result).toMatchObject({ delivery: 'received', receipt: { draft_id: first.draftId } })
  expect(reopened.view).toMatchObject({ delivery: 'received', receipt: { draft_id: first.draftId } })
  expect(reopened.repeated.receipt?.receipt_id).toBe(first.result.receipt?.receipt_id)
  expect(mock.posts).toHaveLength(1)
  expect(mock.jobsCreated).toBe(1)
  expect(mock.optionsReads).toBe(1)
  await freshPage.close()
})

test('unknown delivery retry ignores changed UI selection and resends the exact stored manifest', async ({ page, context }) => {
  const serverId = 'bb5b6801-a49e-4db5-b3a4-a1f564ade305'
  const mock = { receipt: null as null | Record<string, unknown>, posts: [] as Array<Record<string, unknown>>, optionsReads: 0, jobsCreated: 0 }
  await context.exposeBinding('__m3InboxUnknownMock', async (_source, operation: string, payload?: any) => {
    if (operation === 'options') {
      mock.optionsReads += 1
      return {
        schema_version: 1, server_id: serverId, knowledge_images_enabled: true, hotel_images_enabled: false,
        knowledge_limits: { max_count: 4, max_bytes: 10 * 1024 * 1024, max_pixels: 25_000_000, max_total_bytes: 16 * 1024 * 1024 },
        hotel_limits: { max_count: 3, max_bytes: 10 * 1024 * 1024, max_pixels: 25_000_000, max_total_bytes: 16 * 1024 * 1024 }, hotel_targets: []
      }
    }
    if (operation === 'receipt') return mock.receipt ? { status: 200, receipt: mock.receipt } : { status: 404 }
    if (operation === 'submit') {
      mock.posts.push(payload.request)
      if (mock.posts.length === 1) return { status: 0 }
      mock.jobsCreated += 1
      const manifest = JSON.parse(payload.request.manifest_json)
      mock.receipt = {
        schema_version: 1,
        receipt_id: 'cb5b6801-a49e-4db5-b3a4-a1f564ade305',
        server_id: serverId, draft_id: payload.draftId, manifest_sha256: payload.request.manifest_sha256,
        purpose: manifest.purpose, target_kind: 'knowledge_item',
        target_id: 'db5b6801-a49e-4db5-b3a4-a1f564ade305',
        initial_job_id: 'eb5b6801-a49e-4db5-b3a4-a1f564ade305',
        received_at: '2026-10-18T10:04:00.000Z', status: 'received'
      }
      return { status: 200, receipt: mock.receipt }
    }
    throw new Error(`unexpected mock operation: ${operation}`)
  })
  await page.route('**/api/**', route => route.abort())
  await page.goto('/mobile')
  const first = await page.evaluate(async serverIdValue => {
    const serviceModule = await import(`${window.location.origin}/src/mobile/inbox-service.ts`)
    const httpModule = await import(`${window.location.origin}/src/mobile/http.ts`)
    const connection = {
      server_id: serverIdValue,
      isSessionCurrent: () => true,
      getOptions: () => (window as any).__m3InboxUnknownMock('options'),
      async getReceipt(draftId: string) {
        const result = await (window as any).__m3InboxUnknownMock('receipt', { draftId })
        if (result.status === 404) throw new httpModule.MobileApiError('not found', 404, 'mobile_inbox_not_found')
        return result.receipt
      },
      async submitDraft(draftId: string, request: unknown) {
        const result = await (window as any).__m3InboxUnknownMock('submit', { draftId, request })
        if (result.status !== 200) throw new Error('response lost before receipt')
        return result.receipt
      },
      getStatus: async () => { throw new Error('not used by this test') }
    }
    const service = serviceModule.createInboxService({ withConnectedInbox: async work => work(connection) })
    const draft = await service.createTextDraft({ text: '原始固定内容' })
    const selection = { purpose: 'knowledge_text' as const, knowledge: { city_hint: null, source_url: null, user_note: null } }
    const firstResult = await service.submitDraft(draft.draft.draft_id, selection)
    return { draftId: draft.draft.draft_id, firstResult, originalSelection: selection }
  }, serverId)

  expect(first.firstResult).toMatchObject({ delivery: 'unconfirmed', submission_outcome: null, receipt: null })
  const freshPage = await context.newPage()
  await freshPage.route('**/api/**', route => route.abort())
  await freshPage.goto('/mobile')
  const retried = await freshPage.evaluate(async values => {
    const serviceModule = await import(`${window.location.origin}/src/mobile/inbox-service.ts`)
    const httpModule = await import(`${window.location.origin}/src/mobile/http.ts`)
    const connection = {
      server_id: values.serverId,
      isSessionCurrent: () => true,
      getOptions: () => (window as any).__m3InboxUnknownMock('options'),
      async getReceipt(draftId: string) {
        const result = await (window as any).__m3InboxUnknownMock('receipt', { draftId })
        if (result.status === 404) throw new httpModule.MobileApiError('not found', 404, 'mobile_inbox_not_found')
        return result.receipt
      },
      async submitDraft(draftId: string, request: unknown) {
        const result = await (window as any).__m3InboxUnknownMock('submit', { draftId, request })
        if (result.status !== 200) throw new Error('response lost before receipt')
        return result.receipt
      },
      getStatus: async () => { throw new Error('not used by this test') }
    }
    const service = serviceModule.createInboxService({ withConnectedInbox: async work => work(connection) })
    const before = await service.readDraft(values.draftId)
    const changedSelection = { purpose: 'knowledge_text' as const, knowledge: { city_hint: null, source_url: 'https://example.test/changed', user_note: 'new UI selection' } }
    const after = await service.submitDraft(values.draftId, changedSelection)
    return { before, after }
  }, { draftId: first.draftId, serverId })

  expect(retried.before).toMatchObject({ delivery: 'unconfirmed', submission_outcome: null })
  expect(retried.after).toMatchObject({ delivery: 'received', receipt: { draft_id: first.draftId } })
  expect(mock.posts).toHaveLength(2)
  expect(mock.posts[0]?.manifest_json).toBe(mock.posts[1]?.manifest_json)
  expect(mock.posts[0]?.manifest_sha256).toBe(mock.posts[1]?.manifest_sha256)
  expect(mock.optionsReads).toBe(1)
  expect(mock.jobsCreated).toBe(1)
  await freshPage.close()
})

test('explicit 413 rejection is recoverable after a new page; timeout remains undeletable', async ({ page, context }) => {
  const serverId = 'bb5b6801-a49e-4db5-b3a4-a1f564ade302'
  await context.exposeBinding('__m3InboxRejectMock', async (_source, operation: string, payload?: any) => {
    if (operation === 'options') return {
      schema_version: 1,
      server_id: serverId,
      knowledge_images_enabled: true,
      hotel_images_enabled: false,
      knowledge_limits: { max_count: 4, max_bytes: 10 * 1024 * 1024, max_pixels: 25_000_000, max_total_bytes: 16 * 1024 * 1024 },
      hotel_limits: { max_count: 3, max_bytes: 10 * 1024 * 1024, max_pixels: 25_000_000, max_total_bytes: 16 * 1024 * 1024 },
      hotel_targets: []
    }
    if (operation === 'receipt') return { status: 404 }
    if (operation === 'submit') {
      const manifest = JSON.parse(payload.request.manifest_json)
      if (manifest.text === 'explicitly-too-large') return { status: 413, code: 'mobile_inbox_too_large' }
      return { status: 0, code: 'network_timeout' }
    }
    throw new Error(`unexpected mock operation: ${operation}`)
  })
  await page.route('**/api/**', route => route.abort())
  await page.goto('/mobile')
  const created = await page.evaluate(async serverIdValue => {
    const serviceModule = await import(`${window.location.origin}/src/mobile/inbox-service.ts`)
    const httpModule = await import(`${window.location.origin}/src/mobile/http.ts`)
    const connection = {
      server_id: serverIdValue,
      isSessionCurrent: () => true,
      getOptions: () => (window as any).__m3InboxRejectMock('options'),
      async getReceipt(draftId: string) {
        const result = await (window as any).__m3InboxRejectMock('receipt', { draftId })
        if (result.status === 404) throw new httpModule.MobileApiError('not found', 404, 'mobile_inbox_not_found')
        return result.receipt
      },
      async submitDraft(draftId: string, request: unknown) {
        const result = await (window as any).__m3InboxRejectMock('submit', { draftId, request })
        if (result.status === 413) throw new httpModule.MobileApiError('too large', 413, result.code)
        throw new Error('network timeout')
      },
      getStatus: async () => { throw new Error('not used by this test') }
    }
    const service = serviceModule.createInboxService({ withConnectedInbox: async work => work(connection) })
    const selection = { purpose: 'knowledge_text' as const, knowledge: { city_hint: null, source_url: null, user_note: null } }
    const rejectedDraft = await service.createTextDraft({ text: 'explicitly-too-large' })
    const rejected = await service.submitDraft(rejectedDraft.draft.draft_id, selection)
    const timeoutDraft = await service.createTextDraft({ text: 'unknown-delivery' })
    const timeout = await service.submitDraft(timeoutDraft.draft.draft_id, selection)
    return { rejectedId: rejectedDraft.draft.draft_id, rejected, timeoutId: timeoutDraft.draft.draft_id, timeout }
  }, serverId)

  expect(created.rejected).toMatchObject({ delivery: 'unconfirmed', submission_outcome: 'rejected', receipt: null, read_only: false })
  expect(created.timeout).toMatchObject({ delivery: 'unconfirmed', submission_outcome: null, receipt: null })

  const freshPage = await context.newPage()
  await freshPage.route('**/api/**', route => route.abort())
  await freshPage.goto('/mobile')
  const recovered = await freshPage.evaluate(async ids => {
    const serviceModule = await import(`${window.location.origin}/src/mobile/inbox-service.ts`)
    const service = serviceModule.inboxService
    const rejected = await service.readDraft(ids.rejectedId)
    const timeout = await service.readDraft(ids.timeoutId)
    await service.deleteDraft(ids.rejectedId)
    let timeoutDeleteCode = ''
    try { await service.deleteDraft(ids.timeoutId) }
    catch (error) { timeoutDeleteCode = (error as { code?: string }).code || '' }
    return {
      rejected,
      timeout,
      rejectedAfterDelete: await service.listDrafts(),
      timeoutAfterRejectedDelete: await service.readDraft(ids.timeoutId),
      timeoutDeleteCode
    }
  }, created)

  expect(recovered.rejected).toMatchObject({ submission_outcome: 'rejected', delivery: 'unconfirmed' })
  expect(recovered.timeout).toMatchObject({ submission_outcome: null, delivery: 'unconfirmed' })
  expect(recovered.rejectedAfterDelete.drafts.some(view => view.draft.draft_id === created.rejectedId)).toBe(false)
  expect(recovered.timeoutDeleteCode).toBe('submission_unconfirmed')
  expect(recovered.timeoutAfterRejectedDelete.draft.draft_id).toBe(created.timeoutId)
  await freshPage.close()
})

test('unknown receipt and unsupported draft metadata stay isolated and never mark content received', async ({ page }) => {
  await page.route('**/api/**', route => route.abort())
  await page.goto('/mobile')
  const result = await page.evaluate(async () => {
    const storeModule = await import(`${window.location.origin}/src/mobile/inbox-store.ts`)
    const validation = await import(`${window.location.origin}/src/mobile/inbox-validation.ts`)
    const databaseName = 'trip-planner.mobile.inbox.m3-corrupt-test.v1'
    const store = storeModule.createIndexedDbInboxStore({ databaseName })
    const draftId = 'bb5b6801-a49e-4db5-b3a4-a1f564ade303'
    const serverId = 'cb5b6801-a49e-4db5-b3a4-a1f564ade303'
    const now = '2026-10-18T10:00:00.000Z'
    const draft = {
      schema_version: 1 as const,
      draft_id: draftId,
      created_at: now,
      purpose_hint: 'knowledge' as const,
      input_type: 'text' as const,
      text: '保留原始攻略文字',
      city_hint: null,
      images: []
    }
    await store.createDraft(draft, new Map())
    const manifest = {
      schema_version: 1 as const,
      draft_id: draftId,
      server_id: serverId,
      purpose: 'knowledge_text' as const,
      created_at: now,
      text: draft.text,
      images: [],
      knowledge: { city_hint: null, source_url: null, user_note: null },
      hotel: null
    }
    const manifestJson = JSON.stringify(manifest)
    const manifestHash = validation.inboxPayloadSha256(manifestJson)
    await store.saveSubmission({
      storage_schema_version: 1,
      saved_at: now,
      sequence: 1,
      server_id: serverId,
      manifest_json: manifestJson,
      manifest_sha256: manifestHash
    })

    const database = await openDb(databaseName)
    await writeRaw(database, 'receipts', `${draftId}/${serverId}/${manifestHash}`, {
      storage_schema_version: 1,
      saved_at: now,
      receipt: { schema_version: 99, draft_id: draftId, server_id: serverId, manifest_sha256: manifestHash }
    })
    await writeRaw(database, 'drafts', 'db5b6801-a49e-4db5-b3a4-a1f564ade303', { storage_schema_version: 99, saved_at: now, wire: {} })
    const scan = await store.listDrafts()
    let writeErrorCode = ''
    try {
      await store.createDraft({ ...draft, draft_id: 'eb5b6801-a49e-4db5-b3a4-a1f564ade303', text: '不可覆盖未知记录' }, new Map())
    } catch (error) { writeErrorCode = (error as { code?: string }).code || '' }
    const after = await store.listDrafts()
    return {
      scan,
      after,
      writeErrorCode,
      localStorageKeys: Object.keys(window.localStorage),
      recordAfter: await store.readDraft(draftId)
    }

    async function openDb(name: string) {
      return new Promise<IDBDatabase>((resolve, reject) => {
        const request = indexedDB.open(name)
        request.onsuccess = () => resolve(request.result)
        request.onerror = () => reject(request.error)
      })
    }
    async function writeRaw(database: IDBDatabase, storeName: string, key: string, value: unknown) {
      await new Promise<void>((resolve, reject) => {
        const transaction = database.transaction(storeName, 'readwrite')
        transaction.objectStore(storeName).put(value, key)
        transaction.oncomplete = () => resolve()
        transaction.onerror = () => reject(transaction.error)
        transaction.onabort = () => reject(transaction.error)
      })
    }
  })

  expect(result.scan.invalid_count).toBeGreaterThanOrEqual(2)
  expect(result.scan.drafts).toHaveLength(1)
  expect(result.scan.drafts[0]).toMatchObject({ delivery: 'unconfirmed', receipt: null, submission_outcome: null, read_only: true })
  expect(result.writeErrorCode).toBe('draft_read_only')
  expect(result.after.drafts).toHaveLength(1)
  expect(result.recordAfter).toBeTruthy()
  expect(result.localStorageKeys).toEqual([])
})

test('IDB delete transaction cannot erase a concurrently committed fixed submission intent', async ({ page }) => {
  await page.route('**/api/**', route => route.abort())
  await page.goto('/mobile')
  const result = await page.evaluate(async () => {
    const storeModule = await import(`${window.location.origin}/src/mobile/inbox-store.ts`)
    const validation = await import(`${window.location.origin}/src/mobile/inbox-validation.ts`)
    const store = storeModule.createIndexedDbInboxStore({ databaseName: 'trip-planner.mobile.inbox.m3-delete-race-test.v1' })
    const draftId = 'bb5b6801-a49e-4db5-b3a4-a1f564ade308'
    const serverId = 'cb5b6801-a49e-4db5-b3a4-a1f564ade308'
    const now = new Date().toISOString()
    const draft = { schema_version: 1 as const, draft_id: draftId, created_at: now, purpose_hint: 'knowledge' as const, input_type: 'text' as const, text: '提交和删除并发', city_hint: null, images: [] }
    await store.createDraft(draft, new Map())
    const manifest = {
      schema_version: 1 as const, draft_id: draftId, server_id: serverId, purpose: 'knowledge_text' as const,
      created_at: now, text: draft.text, images: [], knowledge: { city_hint: null, source_url: null, user_note: null }, hotel: null
    }
    const manifestJson = JSON.stringify(manifest)
    const record = {
      storage_schema_version: 1 as const, saved_at: now, sequence: 1, server_id: serverId,
      manifest_json: manifestJson, manifest_sha256: validation.inboxPayloadSha256(manifestJson)
    }
    const deletion = { storage_schema_version: 1 as const, saved_at: now, draft_id: draftId, deleted_at: now }
    const [saveResult, deleteResult] = await Promise.allSettled([store.saveSubmission(record), store.deleteDraft(deletion)])
    const storedDraft = await store.readDraft(draftId)
    const storedSubmission = await store.readSubmission(draftId)
    return { saveResult: saveResult.status, deleteResult: deleteResult.status, hasDraft: !!storedDraft, hasSubmission: !!storedSubmission }
  })

  expect(result.saveResult === 'fulfilled' || result.deleteResult === 'fulfilled').toBe(true)
  if (!result.hasDraft) expect(result.hasSubmission).toBe(false)
  if (result.hasSubmission) expect(result.hasDraft).toBe(true)
})

test('M3 local stores leave existing M1/M2 IndexedDB and private-file bytes unchanged', async ({ page, context }) => {
  await context.addInitScript({ content: `window.__makeM3PersistentFilesystemFixture = ${makePersistentFilesystemFixture.toString()}` })
  await page.route('**/api/**', route => route.abort())
  await page.goto('/mobile')
  const result = await page.evaluate(async () => {
    const storeModule = await import(`${window.location.origin}/src/mobile/inbox-store.ts`)
    const beforeLocalStorage = JSON.stringify(Object.keys(window.localStorage))
    const snapshotBytes = new Uint8Array([0, 17, 34, 128, 255])
    const notebookBytes = new Uint8Array([255, 91, 0, 19, 42])
    await saveRow('trip-planner.mobile.snapshots.v1', ['snapshots'], 'm1-sentinel', snapshotBytes)
    await saveRow('trip-planner.mobile.notebooks.v1', ['notebooks', 'receipts'], 'm2-sentinel', notebookBytes)

    const filesystem = await (window as any).__makeM3PersistentFilesystemFixture()
    await filesystem.mkdir({ path: 'trip-planner/mobile-snapshots/v1', recursive: true })
    await filesystem.writeFile({ path: 'trip-planner/mobile-snapshots/v1/sentinel.bin', data: 'M1-filesystem-original', encoding: 'utf8' })
    await filesystem.mkdir({ path: 'trip-planner/mobile-notebooks/v1', recursive: true })
    await filesystem.writeFile({ path: 'trip-planner/mobile-notebooks/v1/sentinel.bin', data: 'M2-filesystem-original', encoding: 'utf8' })

    const now = '2026-10-18T10:00:00.000Z'
    const draft = {
      schema_version: 1 as const,
      draft_id: 'bb5b6801-a49e-4db5-b3a4-a1f564ade306',
      created_at: now,
      purpose_hint: 'undecided' as const,
      input_type: 'text' as const,
      text: 'M3独立文字草稿',
      city_hint: null,
      images: []
    }
    const browserStore = storeModule.createIndexedDbInboxStore()
    const nativeStore = storeModule.createFilesystemInboxStore(filesystem)
    await browserStore.createDraft(draft, new Map())
    await nativeStore.createDraft({ ...draft, draft_id: 'cb5b6801-a49e-4db5-b3a4-a1f564ade306' }, new Map())

    const snapshotAfter = await readRow('trip-planner.mobile.snapshots.v1', 'snapshots', 'm1-sentinel')
    const notebookAfter = await readRow('trip-planner.mobile.notebooks.v1', 'notebooks', 'm2-sentinel')
    const snapshotFileAfter = await filesystem.readFile({ path: 'trip-planner/mobile-snapshots/v1/sentinel.bin', encoding: 'utf8' })
    const notebookFileAfter = await filesystem.readFile({ path: 'trip-planner/mobile-notebooks/v1/sentinel.bin', encoding: 'utf8' })
    return {
      snapshotBefore: [...snapshotBytes],
      snapshotAfter: [...snapshotAfter],
      notebookBefore: [...notebookBytes],
      notebookAfter: [...notebookAfter],
      snapshotFileAfter: snapshotFileAfter.data,
      notebookFileAfter: notebookFileAfter.data,
      localStorageBefore: beforeLocalStorage,
      localStorageAfter: JSON.stringify(Object.keys(window.localStorage))
    }

    async function saveRow(databaseName: string, names: string[], key: string, value: Uint8Array) {
      const database = await openDb(databaseName, names)
      await new Promise<void>((resolve, reject) => {
        const transaction = database.transaction(names[0]!, 'readwrite')
        transaction.objectStore(names[0]!).put(value, key)
        transaction.oncomplete = () => resolve()
        transaction.onerror = () => reject(transaction.error)
        transaction.onabort = () => reject(transaction.error)
      })
    }
    async function readRow(databaseName: string, storeName: string, key: string) {
      const database = await openDb(databaseName, [storeName])
      return new Promise<Uint8Array>((resolve, reject) => {
        const transaction = database.transaction(storeName, 'readonly')
        const request = transaction.objectStore(storeName).get(key)
        request.onsuccess = () => resolve(request.result as Uint8Array)
        request.onerror = () => reject(request.error)
      })
    }
    async function openDb(databaseName: string, names: string[]) {
      return new Promise<IDBDatabase>((resolve, reject) => {
        const request = indexedDB.open(databaseName, 1)
        request.onupgradeneeded = () => { for (const name of names) request.result.createObjectStore(name) }
        request.onsuccess = () => resolve(request.result)
        request.onerror = () => reject(request.error)
      })
    }
  })

  expect(result.snapshotAfter).toEqual(result.snapshotBefore)
  expect(result.notebookAfter).toEqual(result.notebookBefore)
  expect(result.snapshotFileAfter).toBe('M1-filesystem-original')
  expect(result.notebookFileAfter).toBe('M2-filesystem-original')
  expect(result.localStorageAfter).toBe(result.localStorageBefore)
})

test('M3 submit alone opts into 60 seconds; existing mobile requests retain 10-second defaults', async ({ page }) => {
  await page.route('**/api/**', route => route.abort())
  await page.goto('/mobile')
  const options = await page.evaluate(async () => {
    const http = await import(`${window.location.origin}/src/mobile/http.ts`)
    const origin = 'http://127.0.0.1:8000'
    const m1 = http.buildNativeHttpOptions(origin, '/api/mobile/trips', { method: 'GET', bearerToken: 'test-bearer' })
    const m2 = http.buildNativeHttpOptions(origin, '/api/mobile/trips/bb5b6801-a49e-4db5-b3a4-a1f564ade307/notebooks/cb5b6801-a49e-4db5-b3a4-a1f564ade307/revisions/1', {
      method: 'POST', bearerToken: 'test-bearer', body: { schema_version: 1 }
    })
    const m3 = http.buildNativeHttpOptions(origin, '/api/mobile/inbox/drafts/db5b6801-a49e-4db5-b3a4-a1f564ade307', {
      method: 'POST', bearerToken: 'test-bearer', body: { schema_version: 1 }, timeoutMs: http.MOBILE_INBOX_SUBMIT_TIMEOUT_MS
    })
    return { m1, m2, m3, uploadTimeout: http.MOBILE_INBOX_SUBMIT_TIMEOUT_MS }
  })
  expect(options.m1).toMatchObject({ connectTimeout: 10_000, readTimeout: 10_000, disableRedirects: true })
  expect(options.m2).toMatchObject({ connectTimeout: 10_000, readTimeout: 10_000, disableRedirects: true })
  expect(options.m3).toMatchObject({ connectTimeout: 60_000, readTimeout: 60_000, disableRedirects: true })
  expect(options.uploadTimeout).toBe(60_000)
})

test('restricted M3 connection exposes only fixed inbox routes and preserves M0-M2 native HTTP defaults', async ({ page }) => {
  await page.route('**/api/**', route => route.abort())
  await page.goto('/mobile')
  const result = await page.evaluate(async () => {
    const platformModule = await import(`${window.location.origin}/src/mobile/platform.ts`)
    const connection = await import(`${window.location.origin}/src/mobile/connection.ts`)
    const calls: Array<{ pathname: string; method: string; connectTimeout: number; readTimeout: number; disableRedirects: boolean; hasBearer: boolean }> = []
    const serverId = 'bb5b6801-a49e-4db5-b3a4-a1f564ade309'
    const expiry = new Date(Date.now() + 60 * 60 * 1000).toISOString()
    let preferenceValue: string | null = null
    platformModule.mobilePlatform.isNative = () => true
    platformModule.mobilePlatform.preferences.get = async () => ({ value: preferenceValue })
    platformModule.mobilePlatform.preferences.set = async ({ value }: { value: string }) => { preferenceValue = value }
    platformModule.mobilePlatform.preferences.remove = async () => { preferenceValue = null }
    platformModule.mobilePlatform.request = async options => {
      const url = new URL(options.url)
      calls.push({
        pathname: url.pathname,
        method: options.method ?? 'GET',
        connectTimeout: options.connectTimeout ?? 0,
        readTimeout: options.readTimeout ?? 0,
        disableRedirects: options.disableRedirects ?? false,
        hasBearer: typeof options.headers?.Authorization === 'string' && options.headers.Authorization.startsWith('Bearer ')
      })
      let data: unknown = { ok: true }
      if (url.pathname.endsWith('/api/mobile/connect')) data = {
        server_id: serverId, protocol_version: 1, access_token: 'test-only-bearer', expires_at: expiry
      }
      return { status: 200, data, headers: {}, url: options.url }
    }

    await connection.connectToComputer('http://127.0.0.1:8000', 'test-only-password')
    await connection.withConnectedMobileRead('trip_list', client => client.request('/api/mobile/trips', { method: 'GET' }))
    const tripId = 'cb5b6801-a49e-4db5-b3a4-a1f564ade309'
    const notebookId = 'db5b6801-a49e-4db5-b3a4-a1f564ade309'
    await connection.withConnectedNotebookBackup(async client => {
      await client.postRevision(tripId, notebookId, 1, { schema_version: 1, payload_json: '{}', payload_sha256: 'a'.repeat(64) } as any)
      await client.getReceipt(tripId, notebookId, 1)
    })
    await connection.withConnectedInbox(async client => {
      const draftId = 'eb5b6801-a49e-4db5-b3a4-a1f564ade309'
      await client.getOptions()
      await client.submitDraft(draftId, { schema_version: 1, manifest_json: '{}', manifest_sha256: 'a'.repeat(64), images: [] })
      await client.getReceipt(draftId)
      await client.getStatus(draftId)
      return Object.keys(client).sort()
    })
    return calls
  })

  const m1 = result.find(call => call.pathname === '/api/mobile/trips')!
  const m2 = result.filter(call => call.pathname.includes('/notebooks/'))
  const m3 = result.filter(call => call.pathname.startsWith('/api/mobile/inbox/'))
  expect(m1).toMatchObject({ connectTimeout: 10_000, readTimeout: 10_000, disableRedirects: true, hasBearer: true })
  expect(m2).toHaveLength(2)
  expect(m2.every(call => call.connectTimeout === 10_000 && call.readTimeout === 10_000)).toBe(true)
  expect(m3.map(call => [call.method, call.connectTimeout, call.readTimeout])).toEqual([
    ['GET', 10_000, 10_000],
    ['POST', 60_000, 60_000],
    ['GET', 10_000, 10_000],
    ['GET', 10_000, 10_000]
  ])
  expect(result.every(call => call.disableRedirects)).toBe(true)
  expect(result.filter(call => !call.pathname.endsWith('/api/mobile/connect')).every(call => call.hasBearer)).toBe(true)
  expect(result.find(call => call.pathname.endsWith('/api/mobile/connect'))?.hasBearer).toBe(false)
})

test('image service validates a selected File then persists and reads back its original bytes', async ({ page }) => {
  await page.route('**/api/**', route => route.abort())
  await page.goto('/mobile')
  const result = await page.evaluate(async png => {
    const storeModule = await import(`${window.location.origin}/src/mobile/inbox-store.ts`)
    const serviceModule = await import(`${window.location.origin}/src/mobile/inbox-service.ts`)
    const validation = await import(`${window.location.origin}/src/mobile/inbox-validation.ts`)
    const original = Uint8Array.from(atob(png), character => character.charCodeAt(0))
    const file = new File([original.slice().buffer as ArrayBuffer], 'selected.png', { type: 'image/png' })
    const store = storeModule.createIndexedDbInboxStore({ databaseName: 'trip-planner.mobile.inbox.m3-file-service-test.v1' })
    const service = serviceModule.createInboxService({ store })
    const saved = await service.createImageDraft({ files: [file], purpose_hint: 'hotel', city_hint: '杭州' })
    const image = await service.readDraftImage(saved.draft.draft_id, saved.draft.images[0]!.asset_id)
    const reopened = await service.readDraft(saved.draft.draft_id)
    const readback = new Uint8Array(await image.arrayBuffer())
    return {
      saved,
      reopened,
      originalSha: validation.inboxBytesSha256(original),
      readbackSha: validation.inboxBytesSha256(readback),
      sameBytes: [...original].every((byte, index) => byte === readback[index]) && original.byteLength === readback.byteLength
    }
  }, pngBase64)

  expect(result.saved).toMatchObject({ delivery: 'local', read_only: false, draft: { purpose_hint: 'hotel', input_type: 'images' } })
  expect(result.reopened.draft.images[0].byte_size).toBeGreaterThan(0)
  expect(result.reopened.draft.images[0].sha256).toBe(result.originalSha)
  expect(result.readbackSha).toBe(result.originalSha)
  expect(result.sameBytes).toBe(true)
})

test('persisted rejection can upgrade to context-stale and a fresh page permits only a new explicit hotel target', async ({ page, context }) => {
  const serverId = 'bb5b6801-a49e-4db5-b3a4-a1f564ade304'
  const oldTarget = {
    session_id: 'cb5b6801-a49e-4db5-b3a4-a1f564ade304',
    trip_id: 'db5b6801-a49e-4db5-b3a4-a1f564ade304',
    trip_version_id: 'eb5b6801-a49e-4db5-b3a4-a1f564ade304',
    plan_hash: 'a'.repeat(64),
    area_id: 'fb5b6801-a49e-4db5-b3a4-a1f564ade304',
    context_hash: 'b'.repeat(64),
    city: '杭州', area_name: '旧住宿区', strategy_label: '中心便利'
  }
  const newTarget = {
    ...oldTarget,
    session_id: '0c5b6801-a49e-4db5-b3a4-a1f564ade304',
    area_id: '1c5b6801-a49e-4db5-b3a4-a1f564ade304',
    area_name: '新住宿区', context_hash: 'c'.repeat(64)
  }
  const state = { target: oldTarget, posts: [] as Array<Record<string, unknown>>, receipt: null as null | Record<string, unknown>, optionsReads: 0 }
  await context.exposeBinding('__m3InboxStaleMock', async (_source, operation: string, payload?: any) => {
    if (operation === 'options') {
      state.optionsReads += 1
      return {
        schema_version: 1, server_id: serverId, knowledge_images_enabled: true, hotel_images_enabled: true,
        knowledge_limits: { max_count: 4, max_bytes: 10 * 1024 * 1024, max_pixels: 25_000_000, max_total_bytes: 16 * 1024 * 1024 },
        hotel_limits: { max_count: 3, max_bytes: 10 * 1024 * 1024, max_pixels: 25_000_000, max_total_bytes: 16 * 1024 * 1024 },
        hotel_targets: [state.target]
      }
    }
    if (operation === 'receipt') return state.receipt ? { status: 200, receipt: state.receipt } : { status: 404 }
    if (operation === 'submit') {
      state.posts.push(payload.request)
      const manifest = JSON.parse(payload.request.manifest_json)
      if (manifest.hotel.session_id === oldTarget.session_id) {
        return state.posts.length === 1
          ? { status: 413, code: 'mobile_inbox_too_large' }
          : { status: 409, code: 'mobile_inbox_context_stale' }
      }
      state.receipt = {
        schema_version: 1,
        receipt_id: '2c5b6801-a49e-4db5-b3a4-a1f564ade304',
        server_id: serverId,
        draft_id: payload.draftId,
        manifest_sha256: payload.request.manifest_sha256,
        purpose: 'hotel_list',
        target_kind: 'hotel_list_batch',
        target_id: '3c5b6801-a49e-4db5-b3a4-a1f564ade304',
        initial_job_id: '4c5b6801-a49e-4db5-b3a4-a1f564ade304',
        received_at: '2026-10-18T10:03:00.000Z',
        status: 'received'
      }
      return { status: 200, receipt: state.receipt }
    }
    throw new Error(`unexpected mock operation: ${operation}`)
  })

  await context.addInitScript({ content: `window.__makeM3PersistentFilesystemFixture = ${makePersistentFilesystemFixture.toString()}` })
  await page.route('**/api/**', route => route.abort())
  await page.goto('/mobile')
  const initial = await page.evaluate(async ({ serverIdValue, target, png }) => {
    const validation = await import(`${window.location.origin}/src/mobile/inbox-validation.ts`)
    const storeModule = await import(`${window.location.origin}/src/mobile/inbox-store.ts`)
    const serviceModule = await import(`${window.location.origin}/src/mobile/inbox-service.ts`)
    const httpModule = await import(`${window.location.origin}/src/mobile/http.ts`)
    const store = storeModule.createIndexedDbInboxStore({ databaseName: 'trip-planner.mobile.inbox.m3-stale-test.v1' })
    const bytes = Uint8Array.from(atob(png), character => character.charCodeAt(0))
    const draftId = '5c5b6801-a49e-4db5-b3a4-a1f564ade304'
    const assetId = '6c5b6801-a49e-4db5-b3a4-a1f564ade304'
    const draft = {
      schema_version: 1 as const, draft_id: draftId, created_at: '2026-10-18T10:00:00.000Z', purpose_hint: 'undecided' as const,
      input_type: 'images' as const, text: null, city_hint: null,
      images: [{ asset_id: assetId, sha256: validation.inboxBytesSha256(bytes), byte_size: bytes.byteLength, mime_type: 'image/png' as const, pixel_width: 1, pixel_height: 1 }]
    }
    await store.createDraft(draft, new Map([[assetId, new Blob([bytes.slice().buffer as ArrayBuffer], { type: 'image/png' })]]))
    const connection = {
      server_id: serverIdValue,
      isSessionCurrent: () => true,
      getOptions: () => (window as any).__m3InboxStaleMock('options'),
      async getReceipt(id: string) {
        const result = await (window as any).__m3InboxStaleMock('receipt', { draftId: id })
        if (result.status === 404) throw new httpModule.MobileApiError('not found', 404, 'mobile_inbox_not_found')
        return result.receipt
      },
      async submitDraft(id: string, request: unknown) {
        const result = await (window as any).__m3InboxStaleMock('submit', { draftId: id, request })
        if (result.status === 413) throw new httpModule.MobileApiError('too large', 413, result.code)
        if (result.status === 409) throw new httpModule.MobileApiError('stale', 409, result.code)
        return result.receipt
      },
      getStatus: async () => { throw new Error('not used by this test') }
    }
    const service = serviceModule.createInboxService({ store, withConnectedInbox: async work => work(connection) })
    const selection = {
      purpose: 'hotel_list' as const,
      hotel: {
        session_id: target.session_id, trip_id: target.trip_id, trip_version_id: target.trip_version_id,
        plan_hash: target.plan_hash, area_id: target.area_id, context_hash: target.context_hash,
        source_platform: 'ctrip' as const, captured_at: '2026-10-18T10:00:00.000Z'
      }
    }
    const rejected = await service.submitDraft(draftId, selection)
    const view = await service.submitDraft(draftId, selection)
    return { draftId, rejected, view }
  }, { serverIdValue: serverId, target: oldTarget, png: pngBase64 })
  expect(initial.rejected).toMatchObject({ delivery: 'unconfirmed', receipt: null, submission_outcome: 'rejected', read_only: false })
  expect(initial.view).toMatchObject({ delivery: 'unconfirmed', receipt: null, submission_outcome: 'context_stale', read_only: false })

  state.target = newTarget
  const freshPage = await context.newPage()
  await freshPage.route('**/api/**', route => route.abort())
  await freshPage.goto('/mobile')
  const reopened = await freshPage.evaluate(async ({ draftId, serverIdValue, target }) => {
    const storeModule = await import(`${window.location.origin}/src/mobile/inbox-store.ts`)
    const serviceModule = await import(`${window.location.origin}/src/mobile/inbox-service.ts`)
    const httpModule = await import(`${window.location.origin}/src/mobile/http.ts`)
    const store = storeModule.createIndexedDbInboxStore({ databaseName: 'trip-planner.mobile.inbox.m3-stale-test.v1' })
    const connection = {
      server_id: serverIdValue,
      isSessionCurrent: () => true,
      getOptions: () => (window as any).__m3InboxStaleMock('options'),
      async getReceipt(id: string) {
        const result = await (window as any).__m3InboxStaleMock('receipt', { draftId: id })
        if (result.status === 404) throw new httpModule.MobileApiError('not found', 404, 'mobile_inbox_not_found')
        return result.receipt
      },
      async submitDraft(id: string, request: unknown) {
        const result = await (window as any).__m3InboxStaleMock('submit', { draftId: id, request })
        if (result.status === 409) throw new httpModule.MobileApiError('stale', 409, result.code)
        return result.receipt
      },
      getStatus: async () => { throw new Error('not used by this test') }
    }
    const service = serviceModule.createInboxService({ store, withConnectedInbox: async work => work(connection) })
    const before = await service.readDraft(draftId)
    const selection = {
      purpose: 'hotel_list' as const,
      hotel: {
        session_id: target.session_id, trip_id: target.trip_id, trip_version_id: target.trip_version_id,
        plan_hash: target.plan_hash, area_id: target.area_id, context_hash: target.context_hash,
        source_platform: 'ctrip' as const, captured_at: '2026-10-18T10:01:00.000Z'
      }
    }
    const after = await service.submitDraft(draftId, selection)
    return { before, after, submission: await store.readSubmission(draftId) }
  }, { draftId: initial.draftId, serverIdValue: serverId, target: newTarget })

  expect(reopened.before.submission_outcome).toBe('context_stale')
  expect(reopened.after).toMatchObject({ delivery: 'received', submission_outcome: null, receipt: { target_kind: 'hotel_list_batch' } })
  expect(reopened.submission?.sequence).toBe(2)
  expect(JSON.parse(reopened.submission!.manifest_json).hotel.session_id).toBe(newTarget.session_id)
  expect(state.posts).toHaveLength(3)
  expect(state.posts[0]?.manifest_json).toBe(state.posts[1]?.manifest_json)
  expect(state.optionsReads).toBe(2)
  await freshPage.close()
})
