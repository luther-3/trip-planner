import { createHash } from 'node:crypto'
import { realFixture } from '../real-fixture.ts'
import { connect as connectTcp } from 'node:net'
import { expect, test, type Page } from '@playwright/test'

// The mobile API is a real isolated FastAPI listener. A second loopback
// listener serves the production dist as a stand-in for app-bundled assets;
// this is a browser/IndexedDB persistence check, not a Native-device test.
const { baseURL: API_ORIGIN } = realFixture('m1')
const ASSET_ORIGIN = 'http://127.0.0.1:8138'
const QA_PASSWORD = 'm1-isolated-qa-password'
const SNAPSHOT_DATABASE = 'trip-planner.mobile.snapshots.v1'
const SNAPSHOT_STORE = 'snapshots'

interface SnapshotWire {
  schema_version: number
  payload_json: string
  payload_sha256: string
}

interface StoredSnapshot {
  storage_schema_version: number
  saved_at: string
  wire: SnapshotWire
}

interface IndexedRecord {
  key: IDBValidKey
  record: StoredSnapshot
}

test('real mobile HTTP download persists in IndexedDB, survives API shutdown, and keeps v1 after v2 download failure', async ({ page, request }, testInfo) => {
  test.setTimeout(120_000)
  await page.setViewportSize({ width: 390, height: 844 })
  const context = page.context()
  const mobileRequests: string[] = []
  page.on('request', browserRequest => {
    const url = new URL(browserRequest.url())
    if (url.origin === API_ORIGIN && url.pathname.startsWith('/api/mobile/')) {
      mobileRequests.push(`${browserRequest.method()} ${url.pathname}`)
    }
  })

  let apiStopped = false
  let assetsStopped = false
  try {
    await page.goto(`${ASSET_ORIGIN}/mobile`)
    await expect(page).toHaveURL(/\/mobile$/)
    await expect(page.getByRole('heading', { name: '行旅计划', exact: true })).toBeVisible()
    await expect(page.getByTestId('empty-trips')).toContainText('尚无已保存的离线行程')

    await page.getByLabel('电脑地址').fill(API_ORIGIN)
    await page.getByLabel('电脑端共享密码').fill(QA_PASSWORD)
    await page.getByRole('button', { name: '连接电脑', exact: true }).click()
    await expect(page.getByTestId('connection-state')).toHaveText('已连接')
    await expect(page.getByLabel('电脑端共享密码')).toHaveValue('')

    // Pairing does not fetch trips automatically; the user explicitly asks.
    await page.getByRole('button', { name: '查看电脑行程', exact: true }).click()
    const computerTrips = page.getByTestId('remote-trips')
    await expect(computerTrips).toBeVisible()
    const firstComputerTrip = computerTrips.getByTestId('computer-trip-item').filter({ hasText: '电脑版本 1' })
    await expect(firstComputerTrip).toContainText('重庆')
    await firstComputerTrip.getByRole('button', { name: '保存到手机', exact: true }).click()

    const savedTrip = page.getByTestId('saved-trip-item')
    await expect(savedTrip).toContainText('版本 1')
    await expect(savedTrip).toContainText('重庆')
    await expect.poll(() => mobileRequests.some(call => call.endsWith(' /api/mobile/connect'))).toBe(true)
    await expect.poll(() => mobileRequests.some(call => call.endsWith(' /api/mobile/trips'))).toBe(true)
    await expect.poll(() => mobileRequests.some(call => call.endsWith('/snapshot'))).toBe(true)

    const initialRecords = await readPersistedSnapshots(page)
    expect(initialRecords).toHaveLength(1)
    const originalRecord = initialRecords[0]!.record
    expect(Object.keys(originalRecord).sort()).toEqual(['saved_at', 'storage_schema_version', 'wire'])
    expect(originalRecord.storage_schema_version).toBe(1)
    expect(originalRecord.wire.schema_version).toBe(1)
    expect(originalRecord.wire.payload_sha256).toMatch(/^[0-9a-f]{64}$/)
    expect(createHash('sha256').update(originalRecord.wire.payload_json, 'utf8').digest('hex'))
      .toBe(originalRecord.wire.payload_sha256)

    const payload = JSON.parse(originalRecord.wire.payload_json) as {
      schema_version: number
      server_id: string
      trip_id: string
      trip_version_id: string
      version_no: number
      plan_hash: string
      plan: { city: string; days: Array<{ attractions: Array<{ name: string }>; hotel: { name: string }; meals: Array<{ name: string }> }> }
      readiness: { state: string; trip_version_id: string; items: Array<{ title: string }> }
      tickets: { state: string; trip_version_id: string; items: Array<{ target_label: string }> }
    }
    expect(payload.schema_version).toBe(1)
    expect(payload.plan.city).toBe('重庆')
    expect(payload.version_no).toBe(1)
    expect(payload.readiness.state).toBe('ready')
    expect(payload.tickets.state).toBe('ready')
    expect(payload.readiness.trip_version_id).toBe(payload.trip_version_id)
    expect(payload.tickets.trip_version_id).toBe(payload.trip_version_id)
    expect(payload.readiness.items.map(item => item.title)).toContain('QA准备事项·随身证件')
    expect(payload.tickets.items.map(item => item.target_label)).toContain('QA景点·洪崖洞体验区')
    expect(payload.plan.days.flatMap(day => day.attractions.map(item => item.name))).toContain('QA景点·洪崖洞体验区')
    expect(payload.plan.days.flatMap(day => day.meals.map(item => item.name))).toContain('QA餐厅·山城小面馆')
    expect(payload.plan.days[0]?.hotel.name).toBe('QA酒店·山城中心旅店')
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true)
    await page.screenshot({ path: testInfo.outputPath('mobile-home-390.png'), fullPage: true })

    // Open from the saved list and check actual UI output from the persistent store.
    await page.getByTestId('open-saved-trip').click()
    await expect(page).toHaveURL(new RegExp(`/mobile/trips/${payload.server_id}/${payload.trip_id}$`))
    await expect.poll(() => page.evaluate(() => window.scrollY)).toBe(0)
    await expect(page.getByTestId('attractions-day-0').getByRole('heading', { name: 'QA景点·洪崖洞体验区', exact: true })).toBeVisible()
    await expect(page.getByRole('heading', { name: 'QA酒店·山城中心旅店', exact: true }).first()).toBeVisible()
    await expect(page.getByText('QA餐厅·山城小面馆', { exact: true })).toBeVisible()
    await expect(page.getByRole('heading', { name: 'QA准备事项·随身证件', exact: true })).toBeVisible()
    await expect(page.getByRole('heading', { name: '门票与预约', exact: true })).toBeVisible()
    await expect(page.getByText('非真实官方资料，仅供快照验收。')).toBeVisible()
    await expect(page.getByText('仅用于M1隔离HTTP验收，不含真实交通、营业或票价核验。')).toBeVisible()
    expect(await page.locator('img').count()).toBe(0)
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true)
    await page.screenshot({ path: testInfo.outputPath('offline-detail-top-390.png'), fullPage: false })

    // Return within the SPA so the active in-memory bearer stays available.
    await page.getByRole('link', { name: '返回离线行程列表' }).click()
    await expect(page).toHaveURL(/\/mobile$/)

    const stateResponse = await request.get(`${API_ORIGIN}/__fixture/state`)
    expect(stateResponse.ok()).toBe(true)
    const fixtureState = await stateResponse.json() as {
      job_count: number
      providers_instantiated: boolean
      worker_started: boolean
    }
    expect(fixtureState).toMatchObject({ job_count: 0, providers_instantiated: false, worker_started: false })

    const advanceResponse = await request.post(`${API_ORIGIN}/__fixture/advance`)
    expect(advanceResponse.ok()).toBe(true)
    const v2 = await advanceResponse.json() as { version_no: number }
    expect(v2.version_no).toBe(2)

    // The current computer version is now v2. Stop only the mini API after the
    // list has arrived, so the attempted v2 snapshot download fails at HTTP.
    await page.getByRole('button', { name: '查看电脑行程', exact: true }).click()
    const secondComputerTrip = page.getByTestId('remote-trips').getByTestId('computer-trip-item').filter({ hasText: '电脑版本 2' })
    await expect(secondComputerTrip).toBeVisible()
    const apiStopResponse = await request.post(`${API_ORIGIN}/__fixture/stop-api`)
    expect(apiStopResponse.ok()).toBe(true)
    apiStopped = true
    const apiUrl = new URL(API_ORIGIN)
    await expect.poll(
      () => tcpListenerClosed(apiUrl.hostname, Number(apiUrl.port)),
      { timeout: 5_000, intervals: [50, 100, 250] }
    ).toBe(true)

    await secondComputerTrip.getByRole('button', { name: '保存到手机', exact: true }).click()
    await expect(page.getByTestId('remote-trip-error')).toContainText('原保存的版本 1 仍可打开')
    await expect.poll(() => mobileRequests.filter(call => call.endsWith('/snapshot')).length).toBe(2)
    await expect(page.getByTestId('saved-trip-item')).toContainText('版本 1')
    const afterFailure = await readPersistedSnapshots(page)
    expect(afterFailure).toHaveLength(1)
    expect(afterFailure[0]!.record).toEqual(originalRecord)
    expect(afterFailure[0]!.record.wire.payload_sha256).toBe(originalRecord.wire.payload_sha256)
    const retainedPayload = JSON.parse(afterFailure[0]!.record.wire.payload_json) as { version_no: number; trip_version_id: string }
    expect(retainedPayload.version_no).toBe(1)
    expect(retainedPayload.trip_version_id).toBe(payload.trip_version_id)

    // A new Page in the same BrowserContext reads IndexedDB, not Vue memory.
    // The API listener is stopped; 8138 remains as the bundled-asset stand-in.
    const offlineRequests: string[] = []
    const offlinePage = await context.newPage()
    offlinePage.setDefaultTimeout(15_000)
    offlinePage.on('request', browserRequest => {
      const url = new URL(browserRequest.url())
      if (isBackendPath(url.pathname)) offlineRequests.push(`${url.origin}${url.pathname}`)
    })
    await context.route('**/*', async route => {
      const url = new URL(route.request().url())
      if (isBackendPath(url.pathname)) {
        offlineRequests.push(`${url.origin}${url.pathname}`)
        await route.abort()
      } else {
        await route.continue()
      }
    })
    await offlinePage.setViewportSize({ width: 390, height: 844 })
    await offlinePage.goto(`${ASSET_ORIGIN}/mobile`)
    await expect(offlinePage.getByTestId('saved-trip-item')).toContainText('版本 1')
    await expect(offlinePage.getByTestId('connection-state')).toHaveText('已记住电脑')
    await offlinePage.getByTestId('open-saved-trip').click()
    await expect.poll(() => offlinePage.evaluate(() => window.scrollY)).toBe(0)
    await expect(offlinePage.getByTestId('attractions-day-0').getByRole('heading', { name: 'QA景点·洪崖洞体验区', exact: true })).toBeVisible()
    await expect(offlinePage.getByRole('heading', { name: 'QA酒店·山城中心旅店', exact: true }).first()).toBeVisible()
    await expect(offlinePage.getByText('QA餐厅·山城小面馆', { exact: true })).toBeVisible()
    await expect(offlinePage.getByRole('heading', { name: 'QA准备事项·随身证件', exact: true })).toBeVisible()
    await expect(offlinePage.getByTestId('ticket-section').getByRole('heading', { name: 'QA景点·洪崖洞体验区', exact: true })).toBeVisible()
    const expectedAttractionCount = payload.plan.days.reduce((total, day) => total + day.attractions.length, 0)
    const expectedMealCount = payload.plan.days.reduce((total, day) => total + day.meals.length, 0)
    await expect(offlinePage.getByTestId('offline-attraction')).toHaveCount(expectedAttractionCount)
    await expect(offlinePage.getByTestId('offline-meal')).toHaveCount(expectedMealCount)
    expect(offlineRequests).toEqual([])
    expect(await offlinePage.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true)

    await offlinePage.setViewportSize({ width: 1280, height: 900 })
    expect(await offlinePage.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true)
    await offlinePage.screenshot({ path: testInfo.outputPath('offline-detail-1280.png'), fullPage: true })

    const reopenedRecords = await readPersistedSnapshots(offlinePage)
    expect(reopenedRecords).toHaveLength(1)
    expect(reopenedRecords[0]!.record).toEqual(originalRecord)
    expect(reopenedRecords[0]!.record.wire.payload_sha256).toBe(originalRecord.wire.payload_sha256)
    expect(JSON.parse(reopenedRecords[0]!.record.wire.payload_json).trip_version_id).toBe(payload.trip_version_id)

    const assetsStopResponse = await request.post(`${ASSET_ORIGIN}/__fixture/stop-assets`)
    expect(assetsStopResponse.ok()).toBe(true)
    assetsStopped = true
  } finally {
    // Ensure both isolated listeners shut down if an assertion fails. Never
    // touch whatever happens to own production port 8000.
    if (!apiStopped) {
      try {
        const response = await request.post(`${API_ORIGIN}/__fixture/stop-api`, { timeout: 3_000 })
        apiStopped = response.ok()
      } catch { /* It may already have been stopped. */ }
    }
    if (!assetsStopped) {
      try {
        const response = await request.post(`${ASSET_ORIGIN}/__fixture/stop-assets`, { timeout: 3_000 })
        assetsStopped = response.ok()
      } catch { /* It may already have been stopped. */ }
    }
  }
})

function isBackendPath(pathname: string): boolean {
  return pathname.startsWith('/api/') || pathname === '/health' || pathname.startsWith('/health/')
}

function tcpListenerClosed(host: string, port: number): Promise<boolean> {
  return new Promise(resolve => {
    const socket = connectTcp(port, host)
    let settled = false
    const finish = (closed: boolean) => {
      if (settled) return
      settled = true
      socket.destroy()
      resolve(closed)
    }
    socket.once('connect', () => finish(false))
    socket.once('error', () => finish(true))
    socket.setTimeout(750, () => finish(false))
  })
}

async function readPersistedSnapshots(page: Page): Promise<IndexedRecord[]> {
  return page.evaluate(async ({ databaseName, objectStoreName }) => {
    const knownDatabases = await indexedDB.databases()
    if (!knownDatabases.some(database => database.name === databaseName)) {
      throw new Error('Snapshot IndexedDB database does not exist')
    }
    const database = await new Promise<IDBDatabase>((resolve, reject) => {
      const request = indexedDB.open(databaseName)
      request.onsuccess = () => resolve(request.result)
      request.onerror = () => reject(request.error)
    })
    if (!database.objectStoreNames.contains(objectStoreName)) {
      database.close()
      throw new Error('Snapshot IndexedDB object store does not exist')
    }
    return new Promise<IndexedRecord[]>((resolve, reject) => {
      const transaction = database.transaction(objectStoreName, 'readonly')
      const cursorRequest = transaction.objectStore(objectStoreName).openCursor()
      const records: IndexedRecord[] = []
      cursorRequest.onsuccess = () => {
        const cursor = cursorRequest.result
        if (!cursor) return
        records.push({ key: cursor.key, record: cursor.value as StoredSnapshot })
        cursor.continue()
      }
      cursorRequest.onerror = () => reject(cursorRequest.error)
      transaction.oncomplete = () => {
        database.close()
        resolve(records)
      }
      transaction.onerror = () => {
        database.close()
        reject(transaction.error)
      }
      transaction.onabort = () => {
        database.close()
        reject(transaction.error)
      }
    })
  }, { databaseName: SNAPSHOT_DATABASE, objectStoreName: SNAPSHOT_STORE })
}
