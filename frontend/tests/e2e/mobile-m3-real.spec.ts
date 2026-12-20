import { createHash } from 'node:crypto'
import { realFixture } from '../real-fixture.ts'
import { deflateSync } from 'node:zlib'
import { connect as connectTcp } from 'node:net'
import { expect, test, type APIRequestContext, type Page, type Route } from '@playwright/test'

// The M3 fixture is a real isolated FastAPI/mobile router backed by temporary
// SQLite. A second listener serves the built frontend as bundled app assets.
// It has no production database, background worker, or real Provider access.
const { baseURL: API_ORIGIN } = realFixture('m3')
const ASSET_ORIGIN = 'http://127.0.0.1:8138'
const QA_PASSWORD = 'm1-isolated-qa-password'
const INBOX_DATABASE = 'trip-planner.mobile.inbox.v1'
const M1_DATABASE = 'trip-planner.mobile.snapshots.v1'
const M2_DATABASE = 'trip-planner.mobile.notebooks.v1'

interface IndexedRow {
  key: string
  value: unknown
}

interface InboxReadback {
  drafts: Array<{ key: string; value: { wire: { payload_json: string; payload_sha256: string } } }>
  assets: Array<{
    key: string
    draft_id: string
    asset_id: string
    byte_size: number
    mime_type: string
    sha256: string
    actual_byte_size: number
    actual_sha256: string
  }>
  receipts: Array<{ key: string; value: { receipt: { draft_id: string; receipt_id: string; manifest_sha256: string } } }>
  statuses: Array<{ key: string; value: { status: { receipt: { draft_id: string }; processing_state: string; checked_at: string } } }>
}

interface M3FixtureState {
  hotel_targets: Array<{ session_id: string; trip_id: string; trip_version_id: string; area_id: string }>
  receipts: Array<{
    draft_id: string
    server_id: string
    manifest_sha256: string
    receipt_id: string
    purpose: string
    target_kind: string
    target_id: string
    initial_job_id: string
  }>
  knowledge_items: Array<{ id: string; input_type: string; status: string }>
  knowledge_assets: Array<{ id: string; sha256: string; byte_size: number }>
  knowledge_artifacts: Array<{ item_id: string; kind: string; provider: string; model_id: string }>
  hotel_batches: Array<{ id: string; session_id: string; status: string; source_platform: string }>
  hotel_assets: Array<{ id: string; batch_id: string; sha256: string; byte_size: number; mime_type: string }>
  hotel_slices: Array<{ id: string; batch_id: string; status: string; source_hash: string }>
  shared_jobs: Array<{ id: string; target_kind: string; target_id: string; job_type: string; status: string; attempt_count: number }>
  shared_job_count: number
  providers: {
    real_provider_calls: number
    fake_calls: Record<string, number>
    fake_instances: Record<string, number>
  }
  worker: { background_started: boolean; run_once_calls: number; active_job_id: string | null }
  m1_m2_baseline: Record<string, { row_count: number; sha256: string }>
  m1_m2_current: Record<string, { row_count: number; sha256: string }>
}

test('M3 inbox saves privately offline, receives idempotently over real HTTP, processes through existing workers, and remains readable after shutdown', async ({ page, request }, testInfo) => {
  test.setTimeout(300_000)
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
  let dropFirstInboxResponse = true
  let dropFirstReceiptProbe = true
  const submittedManifests: Array<{ draft_id: string; manifest_sha256: string; manifest_json: string }> = []
  const lostResponseReceipts: Array<Record<string, unknown>> = []

  try {
    // The inbox is a true public mobile-shell route, and boot/capture do not
    // probe health or contact the remembered computer.
    await page.goto(`${ASSET_ORIGIN}/mobile`)
    const inboxLink = page.getByTestId('open-mobile-inbox')
    await expect(inboxLink).toHaveAttribute('href', '/mobile/inbox')
    await inboxLink.click()
    await expect(page).toHaveURL(`${ASSET_ORIGIN}/mobile/inbox`)
    await expect(page.getByTestId('inbox-connection-state')).toContainText('当前未连接电脑')
    expect(mobileRequests).toEqual([])

    // Saving is explicit. A blocked route change leaves dirty text intact.
    const noteText = 'M3本机草稿：山城步道后记得带雨具。'
    await page.getByTestId('inbox-capture-text').fill(noteText)
    await page.getByRole('link', { name: '返回行旅计划' }).click()
    await expect(page).toHaveURL(`${ASSET_ORIGIN}/mobile/inbox`)
    await expect(page.getByTestId('inbox-page-message')).toContainText('尚未保存的输入')
    await expect(page.getByTestId('inbox-capture-text')).toHaveValue(noteText)
    await page.getByRole('button', { name: '保存到本机', exact: true }).click()
    await expect(page.getByTestId('inbox-page-message')).toContainText('私有资料读回校验成功')
    await expect(page.getByTestId('saved-draft-text')).toHaveText(noteText)

    // Use a real synthetic PNG. Switching drafts while its File is still only
    // in component memory is blocked; after save, a new Page reads stored bytes.
    const syntheticPng = makePng(3, 2)
    await page.getByTestId('capture-image-mode').click()
    await page.getByTestId('inbox-image-input').setInputFiles({
      name: 'synthetic-hotel-list.png',
      mimeType: 'image/png',
      buffer: syntheticPng
    })
    await page.getByTestId('inbox-draft-text').click()
    await expect(page.getByTestId('inbox-page-message')).toContainText('未保存输入')
    await expect(page.getByTestId('selected-inbox-files')).toContainText('synthetic-hotel-list.png')
    await page.getByRole('button', { name: '保存到本机', exact: true }).click()
    await expect(page.getByTestId('saved-draft-images').locator('img')).toBeVisible()
    await expect.poll(() => page.getByTestId('saved-draft-images').locator('img').evaluate(image => (image as HTMLImageElement).naturalWidth)).toBe(3)

    const inboxBeforeNetwork = await readInboxStore(page)
    expect(inboxBeforeNetwork.drafts).toHaveLength(2)
    expect(inboxBeforeNetwork.assets).toHaveLength(1)
    expect(inboxBeforeNetwork.assets[0]).toMatchObject({
      byte_size: syntheticPng.byteLength,
      mime_type: 'image/png',
      sha256: createHash('sha256').update(syntheticPng).digest('hex'),
      actual_byte_size: syntheticPng.byteLength,
      actual_sha256: createHash('sha256').update(syntheticPng).digest('hex')
    })
    expect(inboxBeforeNetwork.receipts).toHaveLength(0)
    await page.screenshot({ path: testInfo.outputPath('m3-offline-inbox-390.png'), fullPage: true })

    // A separate Page cold-opens both text and original image from IndexedDB;
    // there is still no API or health traffic.
    const localReopen = await context.newPage()
    const coldOpenRequests: string[] = []
    localReopen.on('request', browserRequest => {
      const url = new URL(browserRequest.url())
      if (url.origin === API_ORIGIN) coldOpenRequests.push(`${browserRequest.method()} ${url.pathname}`)
    })
    await localReopen.setViewportSize({ width: 390, height: 844 })
    await localReopen.goto(`${ASSET_ORIGIN}/mobile/inbox`)
    await localReopen.getByTestId('inbox-draft-text').click()
    await expect(localReopen.getByTestId('saved-draft-text')).toHaveText(noteText)
    await localReopen.getByTestId('inbox-draft-images').click()
    await expect.poll(() => localReopen.getByTestId('saved-draft-images').locator('img').evaluate(image => (image as HTMLImageElement).naturalWidth)).toBe(3)
    expect(coldOpenRequests).toEqual([])
    await localReopen.close()

    // Keep explicit M1 and M2 data in the browser before exercising M3 so the
    // final assertions prove both old local protocols remain byte-for-byte unchanged.
    await page.getByRole('link', { name: '返回行旅计划' }).click()
    await page.getByLabel('电脑地址').fill(API_ORIGIN)
    await page.getByLabel('电脑端共享密码').fill(QA_PASSWORD)
    await page.getByRole('button', { name: '连接电脑', exact: true }).click()
    await expect(page.getByTestId('connection-state')).toHaveText('已连接')
    await page.getByRole('button', { name: '查看电脑行程', exact: true }).click()
    const seededTrip = page.getByTestId('remote-trips').getByTestId('computer-trip-item').first()
    await expect(seededTrip).toBeVisible()
    await seededTrip.getByRole('button', { name: '保存到手机', exact: true }).click()
    await expect(page.getByTestId('saved-trip-item')).toContainText('版本 1')
    await page.getByTestId('open-saved-trip').click()
    await expect(page).toHaveURL(/\/mobile\/trips\/[0-9a-f-]+\/[0-9a-f-]+$/i)
    await page.getByRole('button', { name: '新增备注', exact: true }).click()
    await page.getByTestId('notebook-text').fill('M2基线：出发前确认雨具。')
    await page.getByRole('button', { name: '保存记录', exact: true }).click()
    await expect(page.getByTestId('notebook-status')).toContainText('已保存在本机修订 1')

    const m1Baseline = await readIndexedRows(page, M1_DATABASE, 'snapshots')
    const m2Baseline = await readIndexedRows(page, M2_DATABASE, 'notebooks')
    expect(m1Baseline.length).toBeGreaterThan(0)
    expect(m2Baseline.length).toBe(1)
    const fixtureBeforeM3 = await getFixtureState(request)
    expect(fixtureBeforeM3.worker).toMatchObject({ background_started: false, run_once_calls: 0, active_job_id: null })
    expect(fixtureBeforeM3.providers.real_provider_calls).toBe(0)
    expect(fixtureBeforeM3.m1_m2_current).toEqual(fixtureBeforeM3.m1_m2_baseline)

    await page.getByRole('link', { name: '返回离线行程列表' }).click()
    await page.getByTestId('open-mobile-inbox').click()
    await expect(page).toHaveURL(`${ASSET_ORIGIN}/mobile/inbox`)
    await page.getByTestId('inbox-draft-text').click()
    await page.getByTestId('load-inbox-options').click()
    await expect(page.getByTestId('inbox-submit-purpose')).toBeVisible()
    const visibleTargetPicker = await page.getByTestId('inbox-submit-panel').innerText()
    expect(visibleTargetPicker).not.toMatch(/[0-9a-f]{8}-[0-9a-f-]{27}/i)
    await page.getByTestId('inbox-submit-purpose').selectOption('knowledge_text')

    // Lose only the browser response, after the real POST has reached the
    // server and committed receipt + domain row + shared job in SQLite.
    const inboxDraftId = await readDraftIdForText(page, noteText)
    const dropCommittedResponse = async (route: Route) => {
      const requestUrl = new URL(route.request().url())
      if (!dropFirstInboxResponse && dropFirstReceiptProbe && route.request().method() === 'GET' && requestUrl.pathname === `/api/mobile/inbox/drafts/${inboxDraftId}/receipt`) {
        // The service probes for a committed receipt after losing the POST
        // response. Hide that one probe too so the UI must preserve unknown
        // delivery and the user's explicit retry can perform the next GET.
        dropFirstReceiptProbe = false
        await route.abort('failed')
        return
      }
      if (dropFirstInboxResponse && route.request().method() === 'POST' && requestUrl.pathname === `/api/mobile/inbox/drafts/${inboxDraftId}`) {
        dropFirstInboxResponse = false
        const body = route.request().postDataJSON() as { draft_id?: string; manifest_json: string; manifest_sha256: string }
        submittedManifests.push({ draft_id: inboxDraftId, manifest_sha256: body.manifest_sha256, manifest_json: body.manifest_json })
        const committed = await route.fetch()
        expect(committed.status()).toBe(200)
        lostResponseReceipts.push(await committed.json() as Record<string, unknown>)
        await route.abort('failed')
        return
      }
      if (route.request().method() === 'POST' && requestUrl.pathname === `/api/mobile/inbox/drafts/${inboxDraftId}`) {
        const body = route.request().postDataJSON() as { manifest_json: string; manifest_sha256: string }
        submittedManifests.push({ draft_id: inboxDraftId, manifest_sha256: body.manifest_sha256, manifest_json: body.manifest_json })
      }
      await route.continue()
    }
    await page.route('**/api/mobile/inbox/drafts/**', dropCommittedResponse)
    await page.getByTestId('submit-inbox-draft').click()
    await expect(page.getByTestId('inbox-unconfirmed')).toBeVisible()
    const stateAfterLostResponse = await getFixtureState(request)
    expect(stateAfterLostResponse.receipts).toHaveLength(1)
    expect(stateAfterLostResponse.receipts[0]).toMatchObject({ draft_id: inboxDraftId, purpose: 'knowledge_text', target_kind: 'knowledge_item' })
    expect(stateAfterLostResponse.knowledge_items).toHaveLength(1)
    expect(stateAfterLostResponse.shared_jobs).toHaveLength(1)
    expect(stateAfterLostResponse.shared_job_count).toBe(1)
    expect(stateAfterLostResponse.providers.real_provider_calls).toBe(0)
    expect(stateAfterLostResponse.worker.run_once_calls).toBe(0)

    // Retry is bound to the original manifest. The server returns/reuses the
    // same durable receipt; no second domain item or shared job is created.
    await page.getByTestId('confirm-inbox-receipt').click()
    await expect(page.getByTestId('inbox-receipt')).toContainText('电脑已持久接收')
    await page.unroute('**/api/mobile/inbox/drafts/**', dropCommittedResponse)
    const stateAfterReceipt = await getFixtureState(request)
    expect(stateAfterReceipt.receipts).toHaveLength(1)
    expect(stateAfterReceipt.knowledge_items).toHaveLength(1)
    expect(stateAfterReceipt.shared_jobs).toHaveLength(1)
    expect(stateAfterReceipt.receipts[0]?.receipt_id).toBe(lostResponseReceipts[0]?.receipt_id)
    expect(submittedManifests.length).toBeGreaterThanOrEqual(1)
    expect(new Set(submittedManifests.map(item => item.manifest_sha256)).size).toBe(1)
    expect(new Set(submittedManifests.map(item => item.manifest_json)).size).toBe(1)

    // The screenshot is explicitly submitted only to the actual target returned
    // by /options; no UUID is supplied by or shown to the user.
    await page.getByTestId('inbox-draft-images').click()
    await expect(page.getByTestId('saved-draft-images')).toBeVisible()
    await page.getByTestId('load-inbox-options').click()
    const hotelOptionsBeforeSubmit = await getFixtureState(request)
    expect(hotelOptionsBeforeSubmit.hotel_targets).toHaveLength(1)
    const chosenHotelTarget = hotelOptionsBeforeSubmit.hotel_targets[0]!
    const targetSelect = page.getByTestId('inbox-hotel-target')
    await page.getByTestId('inbox-submit-purpose').selectOption('hotel_list')
    await targetSelect.selectOption({ index: 1 })
    await page.getByTestId('inbox-hotel-platform').selectOption('meituan')
    await expect(page.getByTestId('default-captured-note')).toContainText('默认暂存时间')
    const hotelDraftId = await readDraftIdForImages(page, 'image/png')
    await page.getByTestId('submit-inbox-draft').click()
    await expect(page.getByTestId('inbox-receipt')).toContainText('电脑已持久接收')

    const stateAfterHotel = await getFixtureState(request)
    // A target with a persisted main batch must disappear from future options.
    expect(stateAfterHotel.hotel_targets).toHaveLength(0)
    expect(stateAfterHotel.receipts).toHaveLength(2)
    const hotelReceipt = stateAfterHotel.receipts.find(receipt => receipt.draft_id === hotelDraftId)
    expect(hotelReceipt).toMatchObject({
      purpose: 'hotel_list',
      target_kind: 'hotel_list_batch'
    })
    expect(stateAfterHotel.knowledge_items).toHaveLength(1)
    expect(stateAfterHotel.hotel_batches).toHaveLength(1)
    expect(stateAfterHotel.hotel_batches[0]).toMatchObject({
      id: hotelReceipt?.target_id,
      session_id: chosenHotelTarget.session_id,
      query_context_hash: chosenHotelTarget.context_hash,
      source_platform: 'meituan'
    })
    expect(stateAfterHotel.shared_jobs).toHaveLength(2)
    expect(stateAfterHotel.shared_job_count).toBe(2)
    expect(stateAfterHotel.providers.real_provider_calls).toBe(0)
    expect(stateAfterHotel.worker.background_started).toBe(false)
    expect(stateAfterHotel.providers.fake_calls.knowledge_ocr).toBe(0)
    expect(stateAfterHotel.providers.fake_calls.hotel_ocr).toBe(0)

    // Exercise actual existing dispatchers through the controlled run-once
    // fixture, never by manually updating job/domain rows or starting a loop.
    const workerEvents: Array<{ event: { target_kind: string }; job: { status: string } }> = []
    for (let index = 0; index < 2; index += 1) {
      const response = await request.post(`${API_ORIGIN}/__fixture/worker/run-once`)
      expect(response.ok()).toBe(true)
      const payload = await response.json() as { processed: boolean; event: { target_kind: string }; job: { status: string }; worker_background_started: boolean; real_provider_calls: number }
      expect(payload.processed).toBe(true)
      expect(payload.worker_background_started).toBe(false)
      expect(payload.real_provider_calls).toBe(0)
      workerEvents.push(payload)
    }
    expect(new Set(workerEvents.map(event => event.event.target_kind))).toEqual(new Set(['knowledge_item', 'hotel_list_batch']))

    const stateAfterWorkers = await getFixtureState(request)
    expect(stateAfterWorkers.worker).toMatchObject({ background_started: false, run_once_calls: 2, active_job_id: null })
    expect(stateAfterWorkers.providers.real_provider_calls).toBe(0)
    expect(stateAfterWorkers.providers.fake_calls.knowledge_extract).toBeGreaterThan(0)
    expect(stateAfterWorkers.providers.fake_calls.hotel_ocr).toBeGreaterThan(0)
    expect(stateAfterWorkers.providers.fake_calls.hotel_extract).toBeGreaterThan(0)
    expect(stateAfterWorkers.shared_jobs.every(job => job.status === 'succeeded')).toBe(true)

    // Processing state is an independent explicit read, not inferred from the
    // initial receipt or job enqueue acknowledgement.
    await page.getByTestId('inbox-draft-text').click()
    await page.getByTestId('refresh-inbox-status').click()
    await expect(page.getByTestId('inbox-processing-state')).not.toContainText('尚未手动读取最新处理状态')
    await page.getByTestId('inbox-draft-images').click()
    await page.getByTestId('refresh-inbox-status').click()
    await expect(page.getByTestId('inbox-processing-state')).not.toContainText('尚未手动读取最新处理状态')

    const inboxAfterProcessing = await readInboxStore(page)
    expect(inboxAfterProcessing.drafts).toHaveLength(2)
    expect(inboxAfterProcessing.assets).toHaveLength(1)
    expect(inboxAfterProcessing.receipts).toHaveLength(2)
    expect(inboxAfterProcessing.statuses).toHaveLength(2)
    const m1After = await readIndexedRows(page, M1_DATABASE, 'snapshots')
    const m2After = await readIndexedRows(page, M2_DATABASE, 'notebooks')
    expect(m1After).toEqual(m1Baseline)
    expect(m2After).toEqual(m2Baseline)
    const stateBeforeShutdown = await getFixtureState(request)
    expect(stateBeforeShutdown.m1_m2_current).toEqual(stateBeforeShutdown.m1_m2_baseline)
    expect(stateBeforeShutdown.m1_m2_current).toEqual(fixtureBeforeM3.m1_m2_current)
    await page.screenshot({ path: testInfo.outputPath('m3-received-and-processed-390.png'), fullPage: true })

    await request.post(`${API_ORIGIN}/__fixture/stop-api`)
    apiStopped = true
    await expect.poll(() => tcpListenerClosed('127.0.0.1', 8137), { timeout: 5_000, intervals: [50, 100, 250] }).toBe(true)

    // With API down, a fresh Page still opens text, original image bytes,
    // receipt and last-seen status from local storage and makes no API request.
    const offlinePage = await context.newPage()
    const offlineRequests: string[] = []
    offlinePage.on('request', browserRequest => {
      const url = new URL(browserRequest.url())
      if (url.origin === API_ORIGIN) offlineRequests.push(`${browserRequest.method()} ${url.pathname}`)
    })
    await offlinePage.setViewportSize({ width: 390, height: 844 })
    await offlinePage.goto(`${ASSET_ORIGIN}/mobile/inbox`)
    await expect(offlinePage.getByTestId('inbox-connection-state')).toContainText('已记住电脑，不等于已连接')
    await offlinePage.getByTestId('inbox-draft-text').click()
    await expect(offlinePage.getByTestId('saved-draft-text')).toHaveText(noteText)
    await expect(offlinePage.getByTestId('inbox-receipt')).toContainText('电脑已持久接收')
    await offlinePage.getByTestId('inbox-draft-images').click()
    await expect(offlinePage.getByTestId('saved-draft-images').locator('img')).toBeVisible()
    await expect.poll(() => offlinePage.getByTestId('saved-draft-images').locator('img').evaluate(image => (image as HTMLImageElement).naturalWidth)).toBe(3)
    await expect(offlinePage.getByTestId('inbox-receipt')).toContainText('电脑已持久接收')
    expect(offlineRequests).toEqual([])
    expect(await offlinePage.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true)
    await offlinePage.setViewportSize({ width: 360, height: 800 })
    expect(await offlinePage.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true)
    await offlinePage.setViewportSize({ width: 390, height: 844 })
    expect(await offlinePage.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true)
    await offlinePage.setViewportSize({ width: 1280, height: 900 })
    expect(await offlinePage.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true)
    await offlinePage.screenshot({ path: testInfo.outputPath('m3-offline-reopen-1280.png'), fullPage: true })

    const finalM1 = await readIndexedRows(offlinePage, M1_DATABASE, 'snapshots')
    const finalM2 = await readIndexedRows(offlinePage, M2_DATABASE, 'notebooks')
    expect(finalM1).toEqual(m1Baseline)
    expect(finalM2).toEqual(m2Baseline)
    const finalInbox = await readInboxStore(offlinePage)
    expect(finalInbox.drafts).toHaveLength(2)
    expect(finalInbox.assets[0]?.actual_sha256).toBe(createHash('sha256').update(syntheticPng).digest('hex'))

    const stopAssets = await request.post(`${ASSET_ORIGIN}/__fixture/stop-assets`)
    expect(stopAssets.ok()).toBe(true)
    assetsStopped = true
    await offlinePage.close()
  } finally {
    // These calls target only the fixture listeners on 8137/8138.
    if (!apiStopped) {
      try {
        const response = await request.post(`${API_ORIGIN}/__fixture/stop-api`, { timeout: 3_000 })
        apiStopped = response.ok()
      } catch { /* The fixture may already be stopped after a prior failure. */ }
    }
    if (!assetsStopped) {
      try {
        const response = await request.post(`${ASSET_ORIGIN}/__fixture/stop-assets`, { timeout: 3_000 })
        assetsStopped = response.ok()
      } catch { /* The fixture may already be stopped after a prior failure. */ }
    }
  }
})

async function getFixtureState(request: APIRequestContext): Promise<M3FixtureState> {
  const response = await request.get(`${API_ORIGIN}/__fixture/inbox-state`)
  expect(response.ok()).toBe(true)
  return await response.json() as M3FixtureState
}

async function readIndexedRows(page: Page, databaseName: string, storeName: string): Promise<IndexedRow[]> {
  return page.evaluate(async ({ databaseName, storeName }) => {
    const database = await new Promise<IDBDatabase>((resolve, reject) => {
      const opening = indexedDB.open(databaseName)
      opening.onsuccess = () => resolve(opening.result)
      opening.onerror = () => reject(opening.error || new Error('Could not open local database'))
    })
    try {
      if (!database.objectStoreNames.contains(storeName)) throw new Error(`Missing local object store ${storeName}`)
      const transaction = database.transaction(storeName, 'readonly')
      const store = transaction.objectStore(storeName)
      return await new Promise<IndexedRow[]>((resolve, reject) => {
        const rows: IndexedRow[] = []
        const cursor = store.openCursor()
        cursor.onsuccess = () => {
          const current = cursor.result
          if (!current) { resolve(rows.sort((left, right) => left.key.localeCompare(right.key))); return }
          rows.push({ key: String(current.key), value: current.value })
          current.continue()
        }
        cursor.onerror = () => reject(cursor.error || new Error('Could not read local rows'))
      })
    } finally {
      database.close()
    }
  }, { databaseName, storeName })
}

async function readInboxStore(page: Page): Promise<InboxReadback> {
  return page.evaluate(async databaseName => {
    const database = await new Promise<IDBDatabase>((resolve, reject) => {
      const opening = indexedDB.open(databaseName)
      opening.onsuccess = () => resolve(opening.result)
      opening.onerror = () => reject(opening.error || new Error('Could not open local inbox'))
    })
    try {
      const readAll = <T>(storeName: string): Promise<Array<{ key: string; value: T }>> => new Promise((resolve, reject) => {
        const transaction = database.transaction(storeName, 'readonly')
        const store = transaction.objectStore(storeName)
        const rows: Array<{ key: string; value: T }> = []
        const cursor = store.openCursor()
        cursor.onsuccess = () => {
          const current = cursor.result
          if (!current) { resolve(rows); return }
          rows.push({ key: String(current.key), value: current.value as T })
          current.continue()
        }
        cursor.onerror = () => reject(cursor.error || new Error(`Could not read ${storeName}`))
      })
      const drafts = await readAll<{ wire: { payload_json: string; payload_sha256: string } }>('drafts')
      const assetsRaw = await readAll<{ storage_schema_version: number; draft_id: string; asset_id: string; sha256: string; byte_size: number; mime_type: string; data: Blob }>('assets')
      const receipts = await readAll<{ receipt: { draft_id: string; receipt_id: string; manifest_sha256: string } }>('receipts')
      const statuses = await readAll<{ status: { receipt: { draft_id: string }; processing_state: string; checked_at: string } }>('statuses')
      const assets = await Promise.all(assetsRaw.map(async ({ key, value }) => {
        const bytes = await value.data.arrayBuffer()
        const digest = await crypto.subtle.digest('SHA-256', bytes)
        const actual_sha256 = Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('')
        return {
          key,
          draft_id: value.draft_id,
          asset_id: value.asset_id,
          byte_size: value.byte_size,
          mime_type: value.mime_type,
          sha256: value.sha256,
          actual_byte_size: bytes.byteLength,
          actual_sha256
        }
      }))
      return { drafts, assets, receipts, statuses }
    } finally {
      database.close()
    }
  }, INBOX_DATABASE) as unknown as Promise<InboxReadback>
}

async function readDraftIdForText(page: Page, expectedText: string): Promise<string> {
  const inbox = await readInboxStore(page)
  const match = inbox.drafts.find(row => JSON.parse(row.value.wire.payload_json).text === expectedText)
  if (!match) throw new Error('Could not find the saved text draft in IndexedDB')
  return JSON.parse(match.value.wire.payload_json).draft_id as string
}

async function readDraftIdForImages(page: Page, expectedMimeType: string): Promise<string> {
  const inbox = await readInboxStore(page)
  const asset = inbox.assets.find(row => row.mime_type === expectedMimeType)
  if (!asset) throw new Error('Could not find the saved image bytes in IndexedDB')
  return asset.draft_id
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

function makePng(width: number, height: number): Buffer {
  const header = Buffer.alloc(13)
  header.writeUInt32BE(width, 0)
  header.writeUInt32BE(height, 4)
  header[8] = 8 // bit depth
  header[9] = 6 // RGBA
  const raw = Buffer.alloc((width * 4 + 1) * height)
  for (let row = 0; row < height; row += 1) {
    const rowOffset = row * (width * 4 + 1)
    raw[rowOffset] = 0 // PNG filter: None
    for (let column = 0; column < width; column += 1) {
      const pixel = rowOffset + 1 + column * 4
      raw[pixel] = 63
      raw[pixel + 1] = 102
      raw[pixel + 2] = 90
      raw[pixel + 3] = 255
    }
  }
  return Buffer.concat([
    Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]),
    pngChunk('IHDR', header),
    pngChunk('IDAT', deflateSync(raw)),
    pngChunk('IEND', Buffer.alloc(0))
  ])
}

function pngChunk(type: string, data: Buffer): Buffer {
  const name = Buffer.from(type, 'ascii')
  const length = Buffer.alloc(4)
  length.writeUInt32BE(data.byteLength, 0)
  const body = Buffer.concat([name, data])
  const checksum = Buffer.alloc(4)
  checksum.writeUInt32BE(crc32(body), 0)
  return Buffer.concat([length, body, checksum])
}

function crc32(input: Buffer): number {
  let crc = 0xffffffff
  for (const byte of input) {
    crc ^= byte
    for (let bit = 0; bit < 8; bit += 1) crc = (crc >>> 1) ^ ((crc & 1) ? 0xedb88320 : 0)
  }
  return (crc ^ 0xffffffff) >>> 0
}
