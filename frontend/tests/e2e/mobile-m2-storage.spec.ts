import { expect, test } from '@playwright/test'
import type { SnapshotPayload } from '../../src/mobile/snapshot-types'

const serverId = 'a7f19ff0-e5d0-4492-8f75-5afe812cb0b3'
const otherServerId = 'e7f19ff0-e5d0-4492-8f75-5afe812cb0b3'
const tripId = 'b7f19ff0-e5d0-4492-8f75-5afe812cb0b3'
const otherTripId = 'f7f19ff0-e5d0-4492-8f75-5afe812cb0b3'
const versionId = 'c7f19ff0-e5d0-4492-8f75-5afe812cb0b3'
const readinessId = 'd7f19ff0-e5d0-4492-8f75-5afe812cb0b3'
const replacementVersionId = 'a8f19ff0-e5d0-4492-8f75-5afe812cb0b3'
const replacementReadinessId = 'b8f19ff0-e5d0-4492-8f75-5afe812cb0b3'
const planHash = 'a'.repeat(64)
const replacementPlanHash = 'b'.repeat(64)
const now = '2026-10-16T12:00:00Z'

function makeSnapshot(
  sourceServer = serverId,
  sourceTrip = tripId,
  sourceVersion = versionId,
  sourceReadinessId = readinessId,
  sourcePlanHash = planHash
): SnapshotPayload {
  return {
    schema_version: 1,
    server_id: sourceServer,
    trip_id: sourceTrip,
    trip_version_id: sourceVersion,
    version_no: 1,
    plan_hash: sourcePlanHash,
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
      trip_version_id: sourceVersion,
      plan_hash: sourcePlanHash,
      captured_at: now,
      items: [{
        id: sourceReadinessId,
        title: '确认开放时间',
        description: '出发前核对',
        target_label: '浙江省博物馆',
        domain: 'audit',
        action_type: 'requirement_check',
        severity: 'important',
        progress: 'pending',
        official_open_at: null,
        official_deadline: null,
        suggested_check_at: null,
        deadline_kind: 'none',
        trusted_url: null,
        materials: [],
        user_note: null,
        user_due_at: null,
        evidence: []
      }]
    },
    tickets: {
      state: 'absent',
      run_id: null,
      trip_version_id: null,
      plan_hash: null,
      captured_at: null,
      items: []
    }
  } as SnapshotPayload
}

test('IndexedDB notebook edits use collection and entry revisions, tombstones, and survive reopening', async ({ page }) => {
  const snapshot = makeSnapshot()
  await page.route('**/api/**', route => route.abort())
  await page.goto('/mobile')

  const result = await page.evaluate(async snapshotValue => {
    const snapshotJsonBefore = JSON.stringify(snapshotValue)
    const snapshotStoreModule = await import(`${window.location.origin}/src/mobile/snapshot-store.ts`)
    const snapshotValidation = await import(`${window.location.origin}/src/mobile/snapshot-validation.ts`)
    const payload_json = JSON.stringify(snapshotValue)
    const snapshotWire = {
      schema_version: 1 as const,
      payload_json,
      payload_sha256: snapshotValidation.snapshotPayloadSha256(payload_json)
    }
    const snapshotStore = snapshotStoreModule.createIndexedDbSnapshotStore()
    const snapshotRecord = await snapshotStore.save(snapshotWire, {
      server_id: snapshotValue.server_id,
      expected: {
        trip_id: snapshotValue.trip_id,
        trip_version_id: snapshotValue.trip_version_id,
        version_no: snapshotValue.version_no,
        plan_hash: snapshotValue.plan_hash,
        city: snapshotValue.plan.city,
        start_date: snapshotValue.plan.start_date,
        end_date: snapshotValue.plan.end_date,
        updated_at: snapshotValue.exported_at
      },
      isSessionCurrent: () => true
    })
    const service = await import(`${window.location.origin}/src/mobile/notebook-service.ts`)
    const initial = await service.readNotebook(snapshotValue)
    const first = await service.saveEntry(snapshotValue, {
      expected_notebook_revision: 0,
      kind: 'note',
      text: '门票订单存在邮箱里',
      anchor: { kind: 'trip', target_id: snapshotValue.trip_id, label: '整个行程' }
    })
    const note = first.notebook!.entries[0]!
    const originalDateNow = Date.now
    Date.now = () => new Date('2020-01-01T00:00:00Z').getTime()
    let second
    try {
      second = await service.saveEntry(snapshotValue, {
        expected_notebook_revision: first.notebook!.revision,
        kind: 'todo',
        text: '出发前再确认开放时间',
        anchor: { kind: 'readiness', target_id: snapshotValue.readiness.items[0]!.id, label: '确认开放时间' }
      })
    } finally {
      Date.now = originalDateNow
    }
    const duplicateReadiness = await service.saveEntry(snapshotValue, {
      expected_notebook_revision: second.notebook!.revision,
      kind: 'todo',
      text: '相同准备事项的重复待办',
      anchor: { kind: 'readiness', target_id: snapshotValue.readiness.items[0]!.id, label: '确认开放时间' }
    })
    const todo = second.notebook!.entries.find((entry: { kind: string }) => entry.kind === 'todo')!
    const checked = await service.setEntryCompleted(snapshotValue, todo.id, true, todo.revision)
    const repeatedCheck = await service.setEntryCompleted(snapshotValue, todo.id, true, checked.notebook!.entries.find((entry: { id: string }) => entry.id === todo.id)!.revision)
    const deleted = await service.deleteEntry(snapshotValue, note.id, note.revision)
    const tombstone = deleted.notebook!.entries.find((entry: { id: string }) => entry.id === note.id)!
    const repeatedDelete = await service.deleteEntry(snapshotValue, note.id, tombstone.revision)
    return {
      initial,
      first,
      second,
      duplicateReadiness,
      checked,
      repeatedCheck,
      deleted,
      repeatedDelete,
      snapshotWire,
      snapshotPayloadUnchanged: JSON.stringify(snapshotValue) === snapshotJsonBefore,
      snapshotRecordHash: snapshotRecord.wire.payload_sha256
    }
  }, snapshot)

  await page.reload()
  const reopened = await page.evaluate(async snapshotValue => {
    const service = await import(`${window.location.origin}/src/mobile/notebook-service.ts`)
    const snapshotStoreModule = await import(`${window.location.origin}/src/mobile/snapshot-store.ts`)
    const snapshotStore = snapshotStoreModule.createIndexedDbSnapshotStore()
    return {
      state: await service.readNotebook(snapshotValue),
      snapshot: await snapshotStore.readTrip(snapshotValue.server_id, snapshotValue.trip_id),
      localStorageKeys: Object.keys(window.localStorage)
    }
  }, snapshot)

  expect(result.initial).toMatchObject({ notebook: null, receipt: null, read_only: false, is_current_revision_backed_up: false })
  expect(result.first.notebook).toMatchObject({ revision: 1, entries: [{ kind: 'note', revision: 1, created_at: expect.any(String) }] })
  expect(result.second.notebook?.revision).toBe(2)
  expect(Date.parse(result.second.notebook!.updated_at)).toBeGreaterThan(Date.parse(result.first.notebook!.updated_at))
  expect(result.duplicateReadiness.notebook?.revision).toBe(2)
  expect(result.duplicateReadiness.warning).toContain('个人记录内容无效')
  expect(result.checked.notebook?.revision).toBe(3)
  expect(result.repeatedCheck.notebook?.revision).toBe(3)
  expect(result.deleted.notebook?.revision).toBe(4)
  expect(result.repeatedDelete.notebook?.revision).toBe(4)
  expect(reopened.state.notebook).toMatchObject({ revision: 4, entries: expect.arrayContaining([
    expect.objectContaining({ kind: 'note', deleted: true, revision: 2 }),
    expect.objectContaining({ kind: 'todo', completed: true, deleted: false, revision: 2 })
  ]) })
  expect(reopened.state.notebook?.entries.find(entry => entry.kind === 'note')?.created_at).toBe(result.first.notebook?.entries[0]?.created_at)
  expect(reopened.state.receipt).toBeNull()
  expect(reopened.state.read_only).toBe(false)
  expect(reopened.state.is_current_revision_backed_up).toBe(false)
  expect(reopened.localStorageKeys).toEqual([])
  expect(result.snapshotPayloadUnchanged).toBe(true)
  expect(reopened.snapshot.record?.wire).toEqual(result.snapshotWire)
  expect(reopened.snapshot.record?.wire.payload_sha256).toBe(result.snapshotRecordHash)
})

test('readiness entries remain attached to exact source version and item ID through re-research and version changes', async ({ page }) => {
  const originalSnapshot = makeSnapshot()
  const sameVersionRebuiltReadiness = makeSnapshot(serverId, tripId, versionId, replacementReadinessId, planHash)
  const newVersionReusesReadinessId = makeSnapshot(serverId, tripId, replacementVersionId, replacementReadinessId, replacementPlanHash)
  await page.route('**/api/**', route => route.abort())
  await page.goto('/mobile')

  const observed = await page.evaluate(async ({ original, rebuilt, nextVersionSnapshot }) => {
    const service = await import(`${window.location.origin}/src/mobile/notebook-service.ts`)
    const originalJson = JSON.stringify(original)
    const first = await service.saveEntry(original, {
      expected_notebook_revision: 0,
      kind: 'todo',
      text: '原版本准备事项',
      anchor: { kind: 'readiness', target_id: original.readiness.items[0]!.id, label: '原始准备事项' }
    })
    const oldEntry = first.notebook!.entries[0]!
    const rebuiltView = await service.readNotebook(rebuilt)
    const checkedOld = await service.setEntryCompleted(rebuilt, oldEntry.id, true, oldEntry.revision)
    const sameVersionNewItem = await service.saveEntry(rebuilt, {
      expected_notebook_revision: checkedOld.notebook!.revision,
      kind: 'todo',
      text: '重新研究后出现的新事项',
      anchor: { kind: 'readiness', target_id: rebuilt.readiness.items[0]!.id, label: '新事项' }
    })
    const nextVersionState = await service.saveEntry(nextVersionSnapshot, {
      expected_notebook_revision: sameVersionNewItem.notebook!.revision,
      kind: 'todo',
      text: '新版本中的事项',
      anchor: { kind: 'readiness', target_id: nextVersionSnapshot.readiness.items[0]!.id, label: '新版本事项' }
    })
    const editedOld = await service.saveEntry(nextVersionSnapshot, {
      expected_notebook_revision: nextVersionState.notebook!.revision,
      expected_entry_revision: checkedOld.notebook!.entries[0]!.revision,
      id: oldEntry.id,
      kind: 'todo',
      text: '仍保留原版本来源的备注',
      anchor: oldEntry.anchor
    })
    return {
      first,
      rebuiltView,
      checkedOld,
      sameVersionNewItem,
      nextVersion: nextVersionState,
      editedOld,
      originalUnchanged: JSON.stringify(original) === originalJson
    }
  }, { original: originalSnapshot, rebuilt: sameVersionRebuiltReadiness, nextVersionSnapshot: newVersionReusesReadinessId })

  expect(observed.rebuiltView.notebook?.entries[0]).toMatchObject({
    source_trip_version_id: versionId,
    source_plan_hash: planHash,
    anchor: { kind: 'readiness', target_id: readinessId },
    completed: false
  })
  expect(observed.checkedOld.notebook?.entries[0]).toMatchObject({
    source_trip_version_id: versionId,
    source_plan_hash: planHash,
    anchor: { target_id: readinessId },
    completed: true
  })
  expect(observed.sameVersionNewItem.notebook?.entries).toHaveLength(2)
  expect(observed.sameVersionNewItem.notebook?.entries[1]).toMatchObject({
    source_trip_version_id: versionId,
    source_plan_hash: planHash,
    anchor: { target_id: replacementReadinessId },
    completed: false
  })
  expect(observed.nextVersion.notebook?.entries).toHaveLength(3)
  expect(observed.nextVersion.notebook?.entries[2]).toMatchObject({
    source_trip_version_id: replacementVersionId,
    source_plan_hash: replacementPlanHash,
    anchor: { target_id: replacementReadinessId },
    completed: false
  })
  expect(observed.editedOld.notebook?.entries[0]).toMatchObject({
    id: observed.first.notebook?.entries[0]?.id,
    revision: 3,
    text: '仍保留原版本来源的备注',
    source_trip_version_id: versionId,
    source_plan_hash: planHash,
    anchor: { target_id: readinessId },
    completed: true
  })
  expect(observed.originalUnchanged).toBe(true)
})

test('unknown higher committed schema keeps the last readable notebook but pauses writes without affecting another trip', async ({ page }) => {
  const snapshot = makeSnapshot()
  const unrelatedTrip = makeSnapshot(serverId, otherTripId)
  await page.route('**/api/**', route => route.abort())
  await page.goto('/mobile')

  const observed = await page.evaluate(async ({ source, otherTrip }) => {
    const service = await import(`${window.location.origin}/src/mobile/notebook-service.ts`)
    const initial = await service.saveEntry(source, {
      expected_notebook_revision: 0,
      kind: 'note',
      text: '保留的可读修订',
      anchor: { kind: 'trip', target_id: source.trip_id, label: '整个行程' }
    })
    const database = await new Promise<IDBDatabase>((resolve, reject) => {
      const request = indexedDB.open('trip-planner.mobile.notebooks.v1', 1)
      request.onsuccess = () => resolve(request.result)
      request.onerror = () => reject(request.error)
    })
    await new Promise<void>((resolve, reject) => {
      const transaction = database.transaction('notebooks', 'readwrite')
      transaction.objectStore('notebooks').add(
        { storage_schema_version: 99, saved_at: '2026-10-16T12:00:00Z', wire: { schema_version: 1, payload_json: '{}', payload_sha256: 'f'.repeat(64) } },
        `${source.server_id}/${source.trip_id}/${initial.notebook!.notebook_id}/n99-${'f'.repeat(64)}`
      )
      transaction.oncomplete = () => resolve()
      transaction.onerror = () => reject(transaction.error)
      transaction.onabort = () => reject(transaction.error)
    })
    database.close()
    const readonly = await service.readNotebook(source)
    const rejectedWrite = await service.saveEntry(source, {
      expected_notebook_revision: initial.notebook!.revision,
      kind: 'note',
      text: '不能覆盖未来格式',
      anchor: { kind: 'trip', target_id: source.trip_id, label: '整个行程' }
    })
    const other = await service.saveEntry(otherTrip, {
      expected_notebook_revision: 0,
      kind: 'note',
      text: '另一个行程仍可写',
      anchor: { kind: 'trip', target_id: otherTrip.trip_id, label: '整个行程' }
    })
    return { initial, readonly, rejectedWrite, other }
  }, { source: snapshot, otherTrip: unrelatedTrip })

  expect(observed.readonly).toMatchObject({ read_only: true, notebook: { revision: 1, entries: [{ text: '保留的可读修订' }] } })
  expect(observed.readonly.warning).toContain('暂停')
  expect(observed.rejectedWrite.read_only).toBe(true)
  expect(observed.rejectedWrite.notebook?.revision).toBe(1)
  expect(observed.rejectedWrite.notebook?.entries.map(entry => entry.text)).toEqual(['保留的可读修订'])
  expect(observed.other.notebook).toMatchObject({ revision: 1, entries: [{ text: '另一个行程仍可写' }] })
  expect(observed.other.read_only).toBe(false)
})

test('IndexedDB serializes concurrent collection edits and rejects a stale whole-notebook revision', async ({ page }) => {
  const snapshot = makeSnapshot()
  await page.route('**/api/**', route => route.abort())
  await page.goto('/mobile')

  const result = await page.evaluate(async snapshotValue => {
    const service = await import(`${window.location.origin}/src/mobile/notebook-service.ts`)
    const first = await service.saveEntry(snapshotValue, {
      expected_notebook_revision: 0,
      kind: 'note',
      text: '原始记录',
      anchor: { kind: 'trip', target_id: snapshotValue.trip_id, label: '整个行程' }
    })
    const [left, right] = await Promise.all([
      service.saveEntry(snapshotValue, {
        expected_notebook_revision: first.notebook!.revision,
        kind: 'note',
        text: '并发编辑A',
        anchor: { kind: 'trip', target_id: snapshotValue.trip_id, label: '整个行程' }
      }),
      service.saveEntry(snapshotValue, {
        expected_notebook_revision: first.notebook!.revision,
        kind: 'todo',
        text: '并发编辑B',
        anchor: { kind: 'trip', target_id: snapshotValue.trip_id, label: '整个行程' }
      })
    ])
    return { left, right }
  }, snapshot)

  expect(result.left.notebook?.revision).toBe(2)
  expect(result.right.notebook?.revision).toBe(2)
  const successCount = [result.left, result.right].filter(item => item.warning === null).length
  expect(successCount).toBe(1)
  const final = result.left.warning === null ? result.left : result.right
  expect(final.notebook?.entries).toHaveLength(2)
  expect(final.notebook?.entries.map(entry => entry.text)).toContain('原始记录')
})

test('native filesystem saves immutable revisions, rechecks the final target, and preserves prior data on failures', async ({ page }) => {
  const snapshot = makeSnapshot()
  await page.route('**/api/**', route => route.abort())
  await page.goto('/mobile')

  const observed = await page.evaluate(async snapshotValue => {
    const platformModule = await import(`${window.location.origin}/src/mobile/platform.ts`)
    const service = await import(`${window.location.origin}/src/mobile/notebook-service.ts`)
    const files = new Map<string, string>()
    const directories = new Set<string>(['DATA'])
    const control = { rename: [] as Array<{ from: string; to: string }>, overwritten: 0, writeCount: 0, failWrite: false, failRename: false, injectSameTarget: false }
    const fullPath = (directory: string, path: string) => `${directory}/${path.replace(/^\/+/, '')}`
    const notFound = () => Object.assign(new Error('No such file or directory'), { code: 'OS-PLUG-FILE-0008' })
    const ensureParents = (path: string) => {
      const parts = path.split('/')
      let current = parts[0] || 'DATA'
      directories.add(current)
      for (const part of parts.slice(1, -1)) { current += `/${part}`; directories.add(current) }
    }
    const fs = {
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
        for (const directory of directories) {
          if (!directory.startsWith(prefix)) continue
          const rest = directory.slice(prefix.length)
          if (rest && !rest.includes('/')) children.set(rest, 'directory')
        }
        for (const path of files.keys()) {
          if (!path.startsWith(prefix)) continue
          const rest = path.slice(prefix.length)
          if (rest && !rest.includes('/')) children.set(rest, 'file')
        }
        return { files: [...children].map(([name, type]) => ({ name, type, size: 0, uri: `file://${prefix}${name}` })) }
      },
      async writeFile(options: { path: string; directory: string; data: string }) {
        control.writeCount += 1
        if (control.failWrite) throw Object.assign(new Error('disk full'), { code: 'OS-PLUG-FILE-0013' })
        const key = fullPath(options.directory, options.path)
        ensureParents(key)
        files.set(key, options.data)
        return { uri: `file://${key}` }
      },
      async readFile(options: { path: string; directory: string }) {
        const key = fullPath(options.directory, options.path)
        const value = files.get(key)
        if (value === undefined) throw notFound()
        if (control.injectSameTarget && options.path.includes('.tmp-') && options.path.includes('/.n')) {
          control.injectSameTarget = false
          const filename = options.path.slice(options.path.lastIndexOf('/') + 1)
          const finalName = filename.slice(1).split('.tmp-')[0]!
          files.set(`${key.slice(0, key.lastIndexOf('/'))}/${finalName}`, value)
        }
        return { data: value }
      },
      async rename(options: { from: string; to: string; directory: string; toDirectory?: string }) {
        const from = fullPath(options.directory, options.from)
        const to = fullPath(options.toDirectory || options.directory, options.to)
        control.rename.push({ from, to })
        if (control.failRename) throw Object.assign(new Error('rename failed'), { code: 'OS-PLUG-FILE-0013' })
        const value = files.get(from)
        if (value === undefined) throw notFound()
        if (files.has(to)) { control.overwritten += 1; throw new Error('fake filesystem refuses overwrite') }
        ensureParents(to)
        files.set(to, value)
        files.delete(from)
      },
      async deleteFile(options: { path: string; directory: string }) { files.delete(fullPath(options.directory, options.path)) }
    }
    const platform = platformModule.mobilePlatform as unknown as { isNative: () => boolean; filesystem: unknown; request: () => Promise<never> }
    platform.isNative = () => true
    platform.filesystem = fs
    platform.request = async () => { throw new Error('local notebook operation must not use HTTP') }

    const first = await service.saveEntry(snapshotValue, {
      expected_notebook_revision: 0,
      kind: 'note',
      text: '首条记录',
      anchor: { kind: 'trip', target_id: snapshotValue.trip_id, label: '整个行程' }
    })
    const restarted = await service.readNotebook(snapshotValue)
    control.injectSameTarget = true
    const raced = await service.saveEntry(snapshotValue, {
      expected_notebook_revision: first.notebook!.revision,
      kind: 'todo',
      text: '本机待办',
      anchor: { kind: 'trip', target_id: snapshotValue.trip_id, label: '整个行程' }
    })
    control.failWrite = true
    const writeFailure = await service.saveEntry(snapshotValue, {
      expected_notebook_revision: raced.notebook!.revision,
      kind: 'note',
      text: '不应覆盖',
      anchor: { kind: 'trip', target_id: snapshotValue.trip_id, label: '整个行程' }
    })
    control.failWrite = false
    control.failRename = true
    const renameFailure = await service.saveEntry(snapshotValue, {
      expected_notebook_revision: raced.notebook!.revision,
      kind: 'note',
      text: 'rename失败',
      anchor: { kind: 'trip', target_id: snapshotValue.trip_id, label: '整个行程' }
    })
    control.failRename = false
    return {
      first,
      restarted,
      raced,
      writeFailure,
      renameFailure,
      rename: control.rename,
      overwritten: control.overwritten,
      leftoverStages: [...files.keys()].filter(path => path.includes('.tmp-')).length,
      files: [...files.keys()]
    }
  }, snapshot)

  expect(observed.first.notebook?.revision).toBe(1)
  expect(observed.restarted.notebook?.notebook_id).toBe(observed.first.notebook?.notebook_id)
  expect(observed.raced.notebook?.revision).toBe(2)
  expect(observed.rename).toHaveLength(2)
  expect(observed.rename[0]?.to).toContain(`/trip-planner/mobile-notebooks/v1/${serverId}/${tripId}/n1-`)
  expect(observed.rename[1]?.to).toContain(`/trip-planner/mobile-notebooks/v1/${serverId}/${tripId}/n3-`)
  expect(observed.overwritten).toBe(0)
  expect(observed.writeFailure.notebook?.revision).toBe(2)
  expect(observed.renameFailure.notebook?.revision).toBe(2)
  expect(observed.writeFailure.warning).toContain('未能保存')
  expect(observed.renameFailure.warning).toContain('未能保存')
  expect(observed.leftoverStages).toBe(0)
  expect(observed.files.some(path => path.includes('/n1-'))).toBe(true)
  expect(observed.files.some(path => path.includes('/n2-'))).toBe(true)
  expect(observed.files.some(path => path.includes('/n3-'))).toBe(false)
})

test('native backup pins revision N, records only N after an in-flight N+1 edit, and recovers a lost POST response', async ({ page }) => {
  const snapshot = makeSnapshot()
  await page.route('**/api/**', route => route.abort())
  await page.goto('/mobile')

  const observed = await page.evaluate(async snapshotValue => {
    const platformModule = await import(`${window.location.origin}/src/mobile/platform.ts`)
    const connection = await import(`${window.location.origin}/src/mobile/connection.ts`)
    const service = await import(`${window.location.origin}/src/mobile/notebook-service.ts`)
    const files = new Map<string, string>()
    const directories = new Set<string>(['DATA'])
    const requests: Array<{ url: string; method: string; headers: Record<string, string>; data?: unknown; disableRedirects?: boolean }> = []
    const receipts = new Map<string, Record<string, unknown>>()
    const receiptAt = new Date().toISOString()
    const expiresAt = new Date(Date.now() + 24 * 60 * 60 * 1000).toISOString()
    const control: { postStarted: boolean; firstPostLostResponse: boolean } = { postStarted: false, firstPostLostResponse: false }
    let startPost: (() => void) | null = null
    let releasePost: (() => void) | null = null
    const postStarted = new Promise<void>(resolve => { startPost = resolve })
    const postGate = new Promise<void>(resolve => { releasePost = resolve })
    const preferences = { value: null as string | null }
    const fullPath = (directory: string, path: string) => `${directory}/${path.replace(/^\/+/, '')}`
    const notFound = () => Object.assign(new Error('No such file or directory'), { code: 'OS-PLUG-FILE-0008' })
    const ensureParents = (path: string) => {
      const parts = path.split('/')
      let current = parts[0] || 'DATA'
      directories.add(current)
      for (const part of parts.slice(1, -1)) { current += `/${part}`; directories.add(current) }
    }
    const fs = {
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
        for (const directory of directories) {
          if (!directory.startsWith(prefix)) continue
          const rest = directory.slice(prefix.length)
          if (rest && !rest.includes('/')) children.set(rest, 'directory')
        }
        for (const path of files.keys()) {
          if (!path.startsWith(prefix)) continue
          const rest = path.slice(prefix.length)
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
        if (files.has(to)) throw new Error('fake filesystem refuses overwrite')
        ensureParents(to)
        files.set(to, value)
        files.delete(from)
      },
      async deleteFile(options: { path: string; directory: string }) { files.delete(fullPath(options.directory, options.path)) }
    }
    const platform = platformModule.mobilePlatform as unknown as {
      isNative: () => boolean
      filesystem: unknown
      request: (options: Record<string, unknown>) => Promise<Record<string, unknown>>
      preferences: {
        get: (options: { key: string }) => Promise<{ value: string | null }>
        set: (options: { key: string; value: string }) => Promise<void>
        remove: (options: { key: string }) => Promise<void>
      }
    }
    platform.isNative = () => true
    platform.filesystem = fs
    platform.preferences = {
      async get() { return { value: preferences.value } },
      async set({ value }) { preferences.value = value },
      async remove() { preferences.value = null }
    }
    platform.request = async rawOptions => {
      const options = rawOptions as { url: string; method: string; headers?: Record<string, string>; data?: unknown; disableRedirects?: boolean }
      const url = new URL(options.url)
      requests.push({ ...options, headers: options.headers || {} })
      if (url.pathname === '/api/mobile/connect') {
        return {
          status: 200,
          data: { server_id: snapshotValue.server_id, protocol_version: 1, access_token: 'm2-demo-access-token', expires_at: expiresAt },
          url: options.url
        }
      }
      if (options.method === 'POST' && /\/revisions\/\d+$/.test(url.pathname)) {
        const wire = options.data as { payload_json: string; payload_sha256: string }
        const notebook = JSON.parse(wire.payload_json) as { notebook_id: string; revision: number }
        const receipt = {
          schema_version: 1,
          receipt_id: 'f7f19ff0-e5d0-4492-8f75-5afe812cb0b3',
          server_id: snapshotValue.server_id,
          trip_id: snapshotValue.trip_id,
          notebook_id: notebook.notebook_id,
          revision: notebook.revision,
          payload_sha256: wire.payload_sha256,
          received_at: receiptAt,
          status: 'stored'
        }
        receipts.set(`${notebook.notebook_id}/${notebook.revision}`, receipt)
        if (notebook.revision === 1 && !control.firstPostLostResponse) {
          control.postStarted = true
          control.firstPostLostResponse = true
          startPost?.()
          await postGate
          throw new Error('simulated connection loss after durable server commit')
        }
        return { status: 200, data: receipt, url: options.url }
      }
      if (options.method === 'GET' && url.pathname.endsWith('/receipt')) {
        const parts = url.pathname.split('/')
        const revision = Number(parts[parts.length - 2])
        const notebookId = parts[parts.length - 4]!
        const receipt = receipts.get(`${notebookId}/${revision}`)
        if (receipt) return { status: 200, data: receipt, url: options.url }
        return { status: 404, data: { detail: { error_code: 'mobile_notebook_not_found' } }, url: options.url }
      }
      throw new Error(`Unexpected native endpoint ${url.pathname}`)
    }

    await connection.connectToComputer('http://192.168.1.20:8000', 'demo-password')
    const first = await service.saveEntry(snapshotValue, {
      expected_notebook_revision: 0,
      kind: 'note',
      text: '备份修订N',
      anchor: { kind: 'trip', target_id: snapshotValue.trip_id, label: '整个行程' }
    })
    const pending = service.backupNotebook(snapshotValue)
    await postStarted
    const second = await service.saveEntry(snapshotValue, {
      expected_notebook_revision: first.notebook!.revision,
      expected_entry_revision: first.notebook!.entries[0]!.revision,
      id: first.notebook!.entries[0]!.id,
      kind: 'note',
      text: '在备份过程中编辑出的N+1',
      anchor: first.notebook!.entries[0]!.anchor
    })
    releasePost?.()
    const oldAck = await pending
    const newAck = await service.backupNotebook(snapshotValue)
    const currentSettings = preferences.value ? JSON.parse(preferences.value) : null
    return {
      first,
      second,
      oldAck,
      newAck,
      currentSettings,
      requestLog: requests.map(request => ({
        pathname: new URL(request.url).pathname,
        method: request.method,
        authorization: request.headers.Authorization,
        disableRedirects: request.disableRedirects,
        data: request.data
      })),
      savedSettingsKeys: currentSettings ? Object.keys(currentSettings).sort() : []
    }
  }, snapshot)

  expect(observed.first.notebook?.revision).toBe(1)
  expect(observed.second.notebook?.revision).toBe(2)
  expect(observed.oldAck.notebook?.revision).toBe(2)
  expect(observed.oldAck.receipt?.revision).toBe(1)
  expect(observed.oldAck.is_current_revision_backed_up).toBe(false)
  expect(observed.newAck.notebook?.revision).toBe(2)
  expect(observed.newAck.receipt?.revision).toBe(2)
  expect(observed.newAck.is_current_revision_backed_up).toBe(true)
  expect(observed.requestLog.map(request => `${request.method} ${request.pathname}`)).toEqual([
    'POST /api/mobile/connect',
    `POST /api/mobile/trips/${tripId}/notebooks/${observed.first.notebook?.notebook_id}/revisions/1`,
    `GET /api/mobile/trips/${tripId}/notebooks/${observed.first.notebook?.notebook_id}/revisions/1/receipt`,
    `POST /api/mobile/trips/${tripId}/notebooks/${observed.first.notebook?.notebook_id}/revisions/2`
  ])
  expect(observed.requestLog.slice(1).every(request => request.authorization === 'Bearer m2-demo-access-token' && request.disableRedirects === true)).toBe(true)
  expect(observed.savedSettingsKeys).toEqual(['connected_at', 'schema_version', 'server_id', 'server_origin'])
  expect(JSON.stringify(observed.currentSettings)).not.toContain('demo-password')
  expect(JSON.stringify(observed.currentSettings)).not.toContain('m2-demo-access-token')
  expect(JSON.stringify(observed.currentSettings)).not.toContain('备份修订N')
})

test('a receipt persisted during forget-and-repair remains in its source namespace and warns instead of claiming current-connection backup', async ({ page }) => {
  const snapshot = makeSnapshot()
  await page.route('**/api/**', route => route.abort())
  await page.goto('/mobile')

  const observed = await page.evaluate(async snapshotValue => {
    const platformModule = await import(`${window.location.origin}/src/mobile/platform.ts`)
    const connection = await import(`${window.location.origin}/src/mobile/connection.ts`)
    const service = await import(`${window.location.origin}/src/mobile/notebook-service.ts`)
    const files = new Map<string, string>()
    const directories = new Set<string>(['DATA'])
    const receipts = new Map<string, Record<string, unknown>>()
    const requests: Array<{ pathname: string; token?: string }> = []
    const replacementServer = 'e7f19ff0-e5d0-4492-8f75-5afe812cb0b3'
    const receiptAt = new Date().toISOString()
    const expiresAt = new Date(Date.now() + 24 * 60 * 60 * 1000).toISOString()
    let holdReceiptWrite = true
    let signalReceiptWrite: (() => void) | null = null
    let releaseReceiptWrite: (() => void) | null = null
    const receiptWriteStarted = new Promise<void>(resolve => { signalReceiptWrite = resolve })
    const receiptWriteGate = new Promise<void>(resolve => { releaseReceiptWrite = resolve })
    const preferences = { value: null as string | null }
    const fullPath = (directory: string, path: string) => `${directory}/${path.replace(/^\/+/, '')}`
    const notFound = () => Object.assign(new Error('No such file or directory'), { code: 'OS-PLUG-FILE-0008' })
    const ensureParents = (path: string) => {
      const parts = path.split('/')
      let current = parts[0] || 'DATA'
      directories.add(current)
      for (const part of parts.slice(1, -1)) { current += `/${part}`; directories.add(current) }
    }
    const fs = {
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
        for (const directory of directories) {
          if (!directory.startsWith(prefix)) continue
          const rest = directory.slice(prefix.length)
          if (rest && !rest.includes('/')) children.set(rest, 'directory')
        }
        for (const path of files.keys()) {
          if (!path.startsWith(prefix)) continue
          const rest = path.slice(prefix.length)
          if (rest && !rest.includes('/')) children.set(rest, 'file')
        }
        return { files: [...children].map(([name, type]) => ({ name, type, size: 0, uri: `file://${prefix}${name}` })) }
      },
      async writeFile(options: { path: string; directory: string; data: string }) {
        const key = fullPath(options.directory, options.path)
        if (holdReceiptWrite && options.path.includes('/.r')) {
          holdReceiptWrite = false
          signalReceiptWrite?.()
          await receiptWriteGate
        }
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
        if (files.has(to)) throw new Error('fake filesystem refuses overwrite')
        ensureParents(to)
        files.set(to, value)
        files.delete(from)
      },
      async deleteFile(options: { path: string; directory: string }) { files.delete(fullPath(options.directory, options.path)) }
    }
    const platform = platformModule.mobilePlatform as unknown as {
      isNative: () => boolean
      filesystem: unknown
      request: (options: Record<string, unknown>) => Promise<Record<string, unknown>>
      preferences: {
        get: (options: { key: string }) => Promise<{ value: string | null }>
        set: (options: { key: string; value: string }) => Promise<void>
        remove: (options: { key: string }) => Promise<void>
      }
    }
    platform.isNative = () => true
    platform.filesystem = fs
    platform.preferences = {
      async get() { return { value: preferences.value } },
      async set({ value }) { preferences.value = value },
      async remove() { preferences.value = null }
    }
    platform.request = async rawOptions => {
      const options = rawOptions as { url: string; method: string; headers?: Record<string, string>; data?: unknown }
      const url = new URL(options.url)
      requests.push({ pathname: url.pathname, token: options.headers?.Authorization })
      if (url.pathname === '/api/mobile/connect') {
        const password = (options.data as { password?: string } | undefined)?.password
        const server = password === 'replacement-demo' ? replacementServer : snapshotValue.server_id
        return { status: 200, data: { server_id: server, protocol_version: 1, access_token: `token-${server}`, expires_at: expiresAt }, url: options.url }
      }
      if (options.method === 'POST' && /\/revisions\/\d+$/.test(url.pathname)) {
        const wire = options.data as { payload_json: string; payload_sha256: string }
        const notebook = JSON.parse(wire.payload_json) as { notebook_id: string; revision: number }
        const receipt = {
          schema_version: 1,
          receipt_id: 'f7f19ff0-e5d0-4492-8f75-5afe812cb0b3',
          server_id: snapshotValue.server_id,
          trip_id: snapshotValue.trip_id,
          notebook_id: notebook.notebook_id,
          revision: notebook.revision,
          payload_sha256: wire.payload_sha256,
          received_at: receiptAt,
          status: 'stored'
        }
        receipts.set(`${notebook.notebook_id}/${notebook.revision}`, receipt)
        return { status: 200, data: receipt, url: options.url }
      }
      throw new Error(`Unexpected native endpoint ${url.pathname}`)
    }

    await connection.connectToComputer('http://192.168.1.20:8000', 'original-demo')
    await service.saveEntry(snapshotValue, {
      expected_notebook_revision: 0,
      kind: 'note',
      text: '原电脑上的记录',
      anchor: { kind: 'trip', target_id: snapshotValue.trip_id, label: '整个行程' }
    })
    const pendingBackup = service.backupNotebook(snapshotValue)
    await receiptWriteStarted
    await connection.forgetComputer()
    await connection.connectToComputer('http://192.168.1.21:8000', 'replacement-demo')
    releaseReceiptWrite?.()
    const outcome = await pendingBackup
    const persisted = await service.readNotebook(snapshotValue)
    return {
      outcome,
      persisted,
      settings: preferences.value ? JSON.parse(preferences.value) : null,
      requestPaths: requests.map(item => item.pathname),
      authHeaders: requests.map(item => item.token)
    }
  }, snapshot)

  expect(observed.outcome.warning).toContain('电脑连接已变化')
  expect(observed.outcome.warning).toContain('不能表示当前连接已备份')
  expect(observed.outcome.receipt).toMatchObject({ server_id: serverId, revision: 1 })
  expect(observed.outcome.is_current_revision_backed_up).toBe(true)
  expect(observed.persisted.receipt).toMatchObject({ server_id: serverId, revision: 1 })
  expect(observed.settings).toMatchObject({ server_origin: 'http://192.168.1.21:8000', server_id: otherServerId })
  expect(observed.requestPaths.filter(path => path.includes('/notebooks/'))).toEqual([
    `/api/mobile/trips/${tripId}/notebooks/${observed.outcome.notebook?.notebook_id}/revisions/1`
  ])
  expect(observed.authHeaders.filter(token => token?.includes('token-'))).toEqual([`Bearer token-${serverId}`])
})
