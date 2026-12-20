import { expect, test } from '@playwright/test'
import { sha256 } from '@noble/hashes/sha2.js'
import { bytesToHex, utf8ToBytes } from '@noble/hashes/utils.js'
import type { RemoteTripItem, SnapshotPayload, SnapshotWire } from '../../src/mobile/snapshot-types'

const serverId = 'a7f19ff0-e5d0-4492-8f75-5afe812cb0b3'
const tripId = 'b7f19ff0-e5d0-4492-8f75-5afe812cb0b3'
const versionId1 = 'c7f19ff0-e5d0-4492-8f75-5afe812cb0b3'
const versionId2 = 'd7f19ff0-e5d0-4492-8f75-5afe812cb0b3'
const planHash = 'a'.repeat(64)
const now = '2026-10-15T12:00:00Z'

function makePayload(versionNo = 1, versionId = versionId1): SnapshotPayload {
  return {
    schema_version: 1,
    server_id: serverId,
    trip_id: tripId,
    trip_version_id: versionId,
    version_no: versionNo,
    plan_hash: planHash,
    trip_created_at: '2026-10-15T10:00:00+00:00',
    exported_at: now,
    plan: {
      city: '杭州',
      start_date: '2026-10-20',
      end_date: '2026-10-20',
      days: [{
        date: '2026-10-20',
        day_index: 0,
        description: '博物馆与西湖',
        transportation: '步行与公交',
        accommodation: '西湖边',
        hotel: {
          name: '西湖酒店',
          address: '杭州市西湖区',
          location: { longitude: 120.14, latitude: 30.25 },
          price_range: '',
          rating: '',
          distance: '',
          type: '',
          estimated_cost: 0
        },
        attractions: [{
          name: '浙江省博物馆',
          address: '杭州市西湖区',
          location: { longitude: 120.13, latitude: 30.26 },
          visit_duration: 90,
          description: '了解地方历史',
          category: '博物馆',
          rating: 0,
          photos: null,
          poi_id: 'poi-public-1',
          image_url: 'https://example.invalid/image.jpg',
          ticket_price: 0
        }],
        meals: [{
          type: 'breakfast',
          name: '早餐提示',
          address: null,
          location: null,
          description: '早餐可自行安排',
          estimated_cost: 0
        }]
      }],
      weather_info: [{
        date: '2026-10-20',
        day_weather: '晴',
        night_weather: '多云',
        day_temp: 22,
        night_temp: '15',
        wind_direction: '东风',
        wind_power: '微风'
      }],
      overall_suggestions: '以当日保存信息为准',
      budget: { total_attractions: 0, total_hotels: 0, total_meals: 0, total_transportation: 0, total: 0 }
    },
    hotel_selection: {
      status: 'user_selected',
      name: '西湖酒店',
      property_id: 'hotel-property-1',
      source_version_id: versionId
    },
    readiness: {
      state: 'ready',
      run_id: 'readiness-run-1',
      trip_version_id: versionId,
      plan_hash: planHash,
      captured_at: now,
      items: [{
        id: 'readiness-item-1',
        title: '确认开放时间',
        description: '出发前再核对一次',
        target_label: '浙江省博物馆',
        domain: 'audit',
        action_type: 'requirement_check',
        severity: 'important',
        progress: 'pending',
        official_open_at: null,
        official_deadline: null,
        suggested_check_at: null,
        deadline_kind: 'none',
        trusted_url: 'https://museum.example.invalid/',
        materials: [],
        user_note: null,
        user_due_at: null,
        evidence: [{
          title: '博物馆官网',
          excerpt: null,
          authority: 'official',
          captured_at: now,
          valid_until: null
        }]
      }]
    },
    tickets: {
      state: 'partial',
      run_id: 'ticket-run-1',
      trip_version_id: versionId,
      plan_hash: planHash,
      captured_at: now,
      items: [{
        id: 'ticket-item-1',
        target_label: '浙江省博物馆',
        visit_date: '2026-10-20',
        requirement: 'unknown',
        real_name_status: 'unknown',
        release_rule: {
          kind: 'unknown',
          fixed_datetime: null,
          advance_days: null,
          daily_time: null,
          timezone: 'Asia/Shanghai'
        },
        official_open_at: null,
        official_deadline: null,
        suggested_check_at: null,
        official_url: null,
        materials: [],
        ticket_price_text: null,
        rule_text: null,
        status: 'unknown',
        checked_at: now,
        valid_until: null,
        evidence: [{
          title: '开放信息待确认',
          excerpt: null,
          authority: 'official',
          source_url: null,
          captured_at: now,
          valid_until: null,
          is_stale: false
        }]
      }]
    }
  }
}

function makeWire(payload: SnapshotPayload): SnapshotWire {
  const payload_json = JSON.stringify(payload)
  return {
    schema_version: 1,
    payload_json,
    payload_sha256: bytesToHex(sha256(utf8ToBytes(payload_json)))
  }
}

function remoteItem(versionNo = 1, versionId = versionId1): RemoteTripItem {
  return {
    trip_id: tripId,
    trip_version_id: versionId,
    version_no: versionNo,
    plan_hash: planHash,
    city: '杭州',
    start_date: '2026-10-20',
    end_date: '2026-10-20',
    updated_at: now
  }
}

test('snapshot wire validates exact UTF-8 digest, public fields, and rejects bad identity/data', async ({ page }) => {
  const validPayload = makePayload()
  const valid = makeWire(validPayload)
  const badLocation = structuredClone(validPayload)
  badLocation.plan.days[0]!.attractions[0]!.location = null as never
  const missingRunIdentity = structuredClone(validPayload)
  missingRunIdentity.readiness.run_id = null
  const malformedNonFinite = JSON.stringify(validPayload).replace('"longitude":120.13', '"longitude":1e400')
  const badDigest = { ...valid, payload_sha256: '0'.repeat(64) }
  const unknownSchema = { ...valid, schema_version: 2 as 1 }

  await page.route('**/api/**', route => route.abort())
  await page.goto('/mobile')
  const results = await page.evaluate(async ({ wires, rawNonFinite }) => {
    const validation = await import(`${window.location.origin}/src/mobile/snapshot-validation.ts`)
    const check = (wire: unknown) => {
      try { validation.assertSnapshotWire(wire); return 'ok' }
      catch (error) { return error instanceof Error && 'code' in error ? String(error.code) : 'failed' }
    }
    const makeRawWire = (payload_json: string) => ({
      schema_version: 1,
      payload_json,
      payload_sha256: validation.snapshotPayloadSha256(payload_json)
    })
    return {
      valid: check(wires.valid),
      badLocation: check(wires.badLocation),
      missingRunIdentity: check(wires.missingRunIdentity),
      nonFinite: check(makeRawWire(rawNonFinite)),
      badDigest: check(wires.badDigest),
      unknownSchema: check(wires.unknownSchema)
    }
  }, {
    wires: {
      valid,
      badLocation: makeWire(badLocation),
      missingRunIdentity: makeWire(missingRunIdentity),
      badDigest,
      unknownSchema
    },
    rawNonFinite: malformedNonFinite
  })

  expect(results).toEqual({
    valid: 'ok',
    badLocation: 'invalid_payload',
    missingRunIdentity: 'invalid_payload',
    nonFinite: 'invalid_payload',
    badDigest: 'invalid_hash',
    unknownSchema: 'unsupported_schema'
  })
})

test('native filesystem uses strict app-private paths, preserves older files on failures, and skips corrupt siblings', async ({ page }) => {
  const payload1 = makePayload(1, versionId1)
  const payload2 = makePayload(2, versionId2)
  const wire1 = makeWire(payload1)
  const wire2 = makeWire(payload2)
  await page.route('**/api/**', route => route.abort())
  await page.goto('/mobile')

  const observed = await page.evaluate(async ({ server, trip, version2, savedAt, payloadWire1, payloadWire2, expected1, expected2 }) => {
    const storeModule = await import(`${window.location.origin}/src/mobile/snapshot-store.ts`)
    const files = new Map<string, string>()
    const directories = new Set<string>(['DATA'])
    const calls = { rename: [] as Array<{ from: string; to: string }>, overwriteCount: 0, writeCount: 0, deleteCount: 0 }
    const switches = { failWrite: false, failRename: false, failDirectory: '', failRead: '' }
    const fullPath = (directory: string, path: string) => `${directory}/${path.replace(/^\/+/, '')}`
    const notFound = () => Object.assign(new Error('No such file or directory'), { code: 'OS-PLUG-FILE-0008' })
    const ensureParents = (path: string) => {
      const parts = path.split('/')
      let current = parts[0] || 'DATA'
      directories.add(current)
      for (const part of parts.slice(1, -1)) {
        current += `/${part}`
        directories.add(current)
      }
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
        if (switches.failDirectory === parent) throw Object.assign(new Error('permission denied'), { code: 'OS-PLUG-FILE-0013' })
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
        calls.writeCount += 1
        if (switches.failWrite) throw Object.assign(new Error('disk full'), { code: 'OS-PLUG-FILE-0013' })
        const key = fullPath(options.directory, options.path)
        ensureParents(key)
        files.set(key, options.data)
        return { uri: `file://${key}` }
      },
      async readFile(options: { path: string; directory: string }) {
        const key = fullPath(options.directory, options.path)
        if (switches.failRead === key) throw Object.assign(new Error('permission denied'), { code: 'OS-PLUG-FILE-0013' })
        const value = files.get(key)
        if (value === undefined) throw notFound()
        return { data: value }
      },
      async rename(options: { from: string; to: string; directory: string; toDirectory?: string }) {
        const from = fullPath(options.directory, options.from)
        const to = fullPath(options.toDirectory || options.directory, options.to)
        calls.rename.push({ from, to })
        if (switches.failRename) throw Object.assign(new Error('rename failed'), { code: 'OS-PLUG-FILE-0013' })
        const value = files.get(from)
        if (value === undefined) throw notFound()
        if (files.has(to)) { calls.overwriteCount += 1; files.delete(to) }
        ensureParents(to)
        files.set(to, value)
        files.delete(from)
      },
      async deleteFile(options: { path: string; directory: string }) {
        calls.deleteCount += 1
        files.delete(fullPath(options.directory, options.path))
      }
    }
    const store = storeModule.createFilesystemSnapshotStore(fs, { root: 'test-snapshots/v1' })
    const secondStore = storeModule.createFilesystemSnapshotStore(fs, { root: 'test-snapshots/v1' })
    const guard = { server_id: server, expected: expected1, isSessionCurrent: () => true }
    const [first, duplicate] = await Promise.all([
      store.save(payloadWire1, guard),
      secondStore.save(payloadWire1, guard)
    ])
    const targetPrefix = `DATA/test-snapshots/v1/${server}/${trip}/`
    const successfulRename = calls.rename[0]
    switches.failWrite = true
    const writeFailure = await store.save(payloadWire2, { ...guard, expected: expected2 }).then(() => 'saved').catch(error => String(error.code))
    switches.failWrite = false
    switches.failRename = true
    const renameFailure = await store.save(payloadWire2, { ...guard, expected: expected2 }).then(() => 'saved').catch(error => String(error.code))
    switches.failRename = false
    const afterFailures = await store.scan()

    const badSchemaPath = `${targetPrefix}v99-${version2}-${'f'.repeat(64)}.json`
    const corruptPath = `${targetPrefix}v98-${version2}-${'e'.repeat(64)}.json`
    files.set(badSchemaPath, JSON.stringify({ storage_schema_version: 99, saved_at: savedAt, wire: payloadWire1 }))
    files.set(corruptPath, '{not-json')
    const withCorruptSiblings = await store.scan()
    switches.failDirectory = targetPrefix.slice(0, -1)
    const ioFailure = await store.scan().then(() => 'readable').catch(error => String(error.code))
    return {
      firstSavedAt: first.saved_at,
      duplicateSavedAt: duplicate.saved_at,
      rename: successfulRename,
      targetPrefix,
      overwriteCount: calls.overwriteCount,
      leftoverStages: [...files.keys()].filter(path => path.includes('.tmp-')).length,
      writeFailure,
      renameFailure,
      afterFailures: afterFailures.trips.map(item => ({ server_id: item.server_id, version_no: item.version_no })),
      invalidCount: withCorruptSiblings.invalid_count,
      validTripsAfterBadFiles: withCorruptSiblings.trips.length,
      ioFailure,
      deleteCount: calls.deleteCount
    }
  }, {
    server: serverId,
    trip: tripId,
    version2: versionId2,
    savedAt: now,
    payloadWire1: wire1,
    payloadWire2: wire2,
    expected1: remoteItem(1, versionId1),
    expected2: remoteItem(2, versionId2)
  })

  expect(observed.firstSavedAt).toBe(observed.duplicateSavedAt)
  expect(observed.rename.from).toContain(`DATA/test-snapshots/v1/${serverId}/${tripId}/.v1-${versionId1}-${wire1.payload_sha256}.json.tmp-`)
  expect(observed.rename.to).toBe(`${observed.targetPrefix}v1-${versionId1}-${wire1.payload_sha256}.json`)
  expect(observed.overwriteCount).toBe(0)
  expect(observed.leftoverStages).toBe(0)
  expect(observed.writeFailure).toBe('storage_write_failed')
  expect(observed.renameFailure).toBe('storage_write_failed')
  expect(observed.afterFailures).toEqual([{ server_id: serverId, version_no: 1 }])
  expect(observed.invalidCount).toBe(2)
  expect(observed.validTripsAfterBadFiles).toBe(1)
  expect(observed.ioFailure).toBe('storage_unavailable')
})

test('native snapshot download is bound to its source session through commit and keeps Preferences allowlisted', async ({ page }) => {
  const payload = makePayload()
  const wire = makeWire(payload)
  const item = remoteItem()
  const replacementServerId = 'e7f19ff0-e5d0-4492-8f75-5afe812cb0b3'
  await page.route('**/api/**', route => route.abort())
  await page.goto('/mobile')

  const observed = await page.evaluate(async ({ originalServer, replacementServer, remoteItemValue, snapshotWire }) => {
    const platformModule = await import(`${window.location.origin}/src/mobile/platform.ts`)
    const connection = await import(`${window.location.origin}/src/mobile/connection.ts`)
    const service = await import(`${window.location.origin}/src/mobile/snapshot-service.ts`)
    const storeModule = await import(`${window.location.origin}/src/mobile/snapshot-store.ts`)
    const platform = platformModule.mobilePlatform as unknown as {
      isNative: () => boolean
      request: (options: Record<string, unknown>) => Promise<Record<string, unknown>>
      filesystem: Record<string, (...args: never[]) => Promise<unknown>>
      preferences: {
        get: (options: { key: string }) => Promise<{ value: string | null }>
        set: (options: { key: string; value: string }) => Promise<void>
        remove: (options: { key: string }) => Promise<void>
      }
    }
    let preferenceValue: string | null = null
    const preferencesCalls: string[] = []
    const requests: Array<{ url: string; method: string; headers: Record<string, string>; data?: unknown; params?: unknown; disableRedirects?: boolean }> = []
    const expiresAt = new Date(Date.now() + 60 * 60 * 1000).toISOString()
    platform.isNative = () => true
    platform.preferences = {
      async get({ key }) { preferencesCalls.push(`get:${key}`); return { value: preferenceValue } },
      async set({ key, value }) { preferencesCalls.push(`set:${key}`); preferenceValue = value },
      async remove({ key }) { preferencesCalls.push(`remove:${key}`); preferenceValue = null }
    }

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
    let signalRenameStarted: (() => void) | undefined
    let allowRename: (() => void) | undefined
    const renameStarted = new Promise<void>(resolve => { signalRenameStarted = resolve })
    const renameGate = new Promise<void>(resolve => { allowRename = resolve })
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
        for (const dir of directories) {
          if (!dir.startsWith(prefix)) continue
          const rest = dir.slice(prefix.length)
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
        signalRenameStarted?.()
        await renameGate
        const value = files.get(from)
        if (value === undefined) throw notFound()
        if (files.has(to)) throw new Error('fake refuses an existing final destination')
        ensureParents(to)
        files.set(to, value)
        files.delete(from)
      },
      async deleteFile(options: { path: string; directory: string }) {
        files.delete(fullPath(options.directory, options.path))
      }
    }
    platform.filesystem = fs as never
    platform.request = async rawOptions => {
      const options = rawOptions as { url: string; method: string; headers?: Record<string, string>; data?: unknown; params?: unknown; disableRedirects?: boolean }
      const url = new URL(options.url)
      requests.push({ ...options, headers: options.headers || {} })
      if (url.pathname === '/api/mobile/connect') {
        const password = (options.data as { password?: string } | undefined)?.password
        const server_id = password === 'replacement-demo' ? replacementServer : originalServer
        return { status: 200, data: { server_id, protocol_version: 1, access_token: `token-${server_id}`, expires_at: expiresAt }, url: options.url }
      }
      if (url.pathname === '/api/mobile/trips') {
        return { status: 200, data: { server_id: originalServer, items: [remoteItemValue], total: 1, offset: 0, limit: 50 }, url: options.url }
      }
      if (url.pathname.endsWith('/snapshot')) return { status: 200, data: snapshotWire, url: options.url }
      throw new Error(`Unexpected native endpoint ${url.pathname}`)
    }

    await connection.connectToComputer('http://192.168.1.20:8000', 'original-demo')
    const listed = await service.listComputerTrips()
    const pendingDownload = service.downloadComputerTrip(listed.items[0]!)
      .then(() => ({ status: 'resolved', code: '' }))
      .catch((error: unknown) => ({ status: 'rejected', code: error && typeof error === 'object' && 'code' in error ? String(error.code) : 'unknown' }))
    await renameStarted
    await connection.forgetComputer()
    await connection.connectToComputer('http://192.168.1.21:8000', 'replacement-demo')
    allowRename?.()
    const outcome = await pendingDownload
    const scan = await storeModule.createFilesystemSnapshotStore(fs as never).scan()
    return {
      outcome,
      listed: { server_id: listed.server_id, count: listed.items.length },
      scan: scan.trips.map((trip: { server_id: string; trip_id: string; version_no: number }) => ({
        server_id: trip.server_id,
        trip_id: trip.trip_id,
        version_no: trip.version_no
      })),
      preferences: preferenceValue ? JSON.parse(preferenceValue) : null,
      preferenceKeys: preferenceValue ? Object.keys(JSON.parse(preferenceValue)).sort() : [],
      preferenceCalls: preferencesCalls,
      listRequest: requests.find(request => new URL(request.url).pathname === '/api/mobile/trips'),
      snapshotRequest: requests.find(request => new URL(request.url).pathname.endsWith('/snapshot')),
      replacementServer
    }
  }, {
    originalServer: serverId,
    replacementServer: replacementServerId,
    remoteItemValue: item,
    snapshotWire: wire
  })

  expect(observed.outcome).toMatchObject({ status: 'rejected', code: 'session_changed' })
  expect(observed.listed).toEqual({ server_id: serverId, count: 1 })
  expect(observed.scan).toEqual([{ server_id: serverId, trip_id: tripId, version_no: 1 }])
  expect(observed.preferences).toMatchObject({ server_origin: 'http://192.168.1.21:8000', server_id: replacementServerId })
  expect(observed.preferenceKeys).toEqual(['connected_at', 'schema_version', 'server_id', 'server_origin'])
  expect(observed.preferenceCalls).not.toContain('set:mobile.session.token')
  expect(observed.listRequest?.params).toEqual({ offset: '0', limit: '50' })
  expect(observed.listRequest?.disableRedirects).toBe(true)
  expect(observed.snapshotRequest?.headers.Authorization).toBe(`Bearer token-${serverId}`)
  expect(observed.snapshotRequest?.disableRedirects).toBe(true)
})

test('IndexedDB snapshot records survive a page restart without using Preferences or localStorage', async ({ page }) => {
  const payload = makePayload()
  const wire = makeWire(payload)
  const databaseName = 'mobile-m1-reopen-test'
  await page.route('**/api/**', route => route.abort())
  await page.goto('/mobile')
  const saved = await page.evaluate(async ({ database, server, wireValue, expected }) => {
    const module = await import(`${window.location.origin}/src/mobile/snapshot-store.ts`)
    const store = module.createIndexedDbSnapshotStore({ databaseName: database })
    const record = await store.save(wireValue, { server_id: server, expected, isSessionCurrent: () => true })
    return { record, scan: await store.scan(), localStorageKeys: Object.keys(window.localStorage) }
  }, { database: databaseName, server: serverId, wireValue: wire, expected: remoteItem() })
  expect(saved.scan.trips).toHaveLength(1)
  expect(saved.scan.trips[0]).toMatchObject({ server_id: serverId, trip_id: tripId, version_no: 1, payload_sha256: wire.payload_sha256 })
  expect(saved.localStorageKeys).toEqual([])

  await page.reload()
  const reopened = await page.evaluate(async ({ database, server, trip }) => {
    const module = await import(`${window.location.origin}/src/mobile/snapshot-store.ts`)
    const store = module.createIndexedDbSnapshotStore({ databaseName: database })
    const result = await store.readTrip(server, trip)
    return { result, localStorageKeys: Object.keys(window.localStorage) }
  }, { database: databaseName, server: serverId, trip: tripId })
  expect(reopened.result.record?.wire.payload_sha256).toBe(wire.payload_sha256)
  expect(reopened.result.payload?.plan.city).toBe('杭州')
  expect(reopened.localStorageKeys).toEqual([])
})
