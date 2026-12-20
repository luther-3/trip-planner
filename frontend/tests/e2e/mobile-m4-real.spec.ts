import { createHash } from 'node:crypto'
import { readFile } from 'node:fs/promises'
import { deflateSync } from 'node:zlib'
import { expect, test, type Page } from '@playwright/test'

import { realFixture } from '../real-fixture.ts'

const { baseURL: APP_ORIGIN, additionalOrigin: RESTORE_ORIGIN = APP_ORIGIN } = realFixture('m4')
const SERVER_ID = 'a7f19ff0-e5d0-4492-8f75-5afe812cb0b3'
const TRIP_ID = 'b7f19ff0-e5d0-4492-8f75-5afe812cb0b3'
const VERSION_ID = 'c7f19ff0-e5d0-4492-8f75-5afe812cb0b3'
const PLAN_HASH = 'a'.repeat(64)
const SAVED_NOTE = '換機備份實際UI驗收·行程備註'
const POST_RESTORE_NOTE = '恢复之后新增的本机备注·必须保留'
const SAVED_DRAFT = '換機備份實際UI驗收·文字草稿'
const API_ORIGIN = new URL(APP_ORIGIN).origin

test('real downloaded M4 backup restores from a file into an independent empty browser context offline', async ({ page, browser }, testInfo) => {
  test.setTimeout(120_000)
  await page.setViewportSize({ width: 390, height: 844 })
  const sourceNetwork: string[] = []
  page.on('request', request => {
    const url = new URL(request.url())
    if (isBackendPath(url.pathname)) sourceNetwork.push(`${url.origin}${url.pathname}`)
  })

  await page.goto(`${APP_ORIGIN}/mobile`)
  await expect(page.getByRole('heading', { name: '行旅计划', exact: true })).toBeVisible()

  const sample = makeSnapshotSeed()
  const png = makePng(3, 2)
  const pngBase64 = png.toString('base64')
  await seedSourceDevice(page, sample.wire, sample.payload, pngBase64)
  await page.reload()
  await expect(page.getByTestId('saved-trip-item')).toContainText('杭州')

  await page.getByTestId('open-mobile-backup').click()
  await expect(page).toHaveURL(/\/mobile\/backup$/)
  await expect(page.getByTestId('backup-state-error')).toHaveCount(0)
  const downloadEvent = page.waitForEvent('download')
  await page.getByTestId('create-personal-backup').click()
  const download = await downloadEvent
  expect(download.suggestedFilename()).toMatch(/^[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}\.json$/)
  const downloadedPath = await download.path()
  expect(downloadedPath).toBeTruthy()
  // Inspect the actual browser-produced download, then select that same file
  // via a file input in an independent empty BrowserContext below.
  const downloadedBytes = await readFile(downloadedPath!)
  expect(downloadedBytes.byteLength).toBeLessThanOrEqual(64 * 1024 * 1024)
  expect(downloadedBytes.subarray(0, 3).toString('hex')).not.toBe('efbbbf')
  const envelope = JSON.parse(downloadedBytes.toString('utf8')) as {
    format: string
    schema_version: number
    backup_id: string
    payload_json: string
    payload_sha256: string
  }
  expect(envelope).toMatchObject({ format: 'trip-planner-personal-backup', schema_version: 1 })
  expect(download.suggestedFilename()).toBe(`${envelope.backup_id}.json`)
  expect(createHash('sha256').update(envelope.payload_json, 'utf8').digest('hex')).toBe(envelope.payload_sha256)
  const exported = JSON.parse(envelope.payload_json) as {
    snapshots: unknown[]
    notebooks: { revisions: unknown[]; receipts: unknown[] }
    inbox: { drafts: Array<{ wire: { payload_json: string } }>; assets: Array<{ data_base64: string }> }
  }
  expect(exported.snapshots).toHaveLength(1)
  expect(exported.notebooks.receipts).toHaveLength(0)
  expect(exported.notebooks.revisions).toHaveLength(1)
  expect(exported.inbox.drafts).toHaveLength(2)
  expect(exported.inbox.assets).toHaveLength(1)
  const imageDraft = exported.inbox.drafts.find(row => JSON.parse(row.wire.payload_json).input_type === 'images')
  const originalImage = Buffer.from(exported.inbox.assets[0]!.data_base64, 'base64')
  const imageMeta = imageDraft && (JSON.parse(imageDraft.wire.payload_json) as { images: Array<{ sha256: string; byte_size: number }> }).images[0]
  expect(imageMeta?.byte_size).toBe(originalImage.byteLength)
  expect(imageMeta?.sha256).toBe(createHash('sha256').update(originalImage).digest('hex'))
  await expect(page.getByTestId('backup-export-status')).toContainText('浏览器下载')

  const restoredContext = await browser.newContext({
    acceptDownloads: true,
    viewport: { width: 390, height: 844 }
  })
  try {
    const restoredPage = await restoredContext.newPage()
    const restoreNetwork: string[] = []
    restoredPage.on('request', request => {
      const url = new URL(request.url())
      if (isBackendPath(url.pathname)) restoreNetwork.push(`${url.origin}${url.pathname}`)
    })
    await restoredPage.goto(`${RESTORE_ORIGIN}/mobile`)
    await expect(restoredPage.getByTestId('empty-trips')).toBeVisible()
    await restoredPage.getByTestId('open-mobile-backup').click()
    await restoredPage.getByTestId('personal-backup-file').setInputFiles(downloadedPath!)
    const preview = restoredPage.getByTestId('backup-preview')
    await expect(preview).toBeVisible()
    await expect(preview).toContainText('1 个行程')
    await expect(preview).toContainText('个人记录版本 / 回执')
    await expect(preview).toContainText('资料草稿 / 原图')
    await expect(preview).toContainText('2 / 1')
    await expect(preview).toContainText('1 / 0')
    await expect(restoredPage.getByTestId('backup-import-empty')).toBeVisible()
    await restoredPage.screenshot({ path: testInfo.outputPath('mobile-m4-preview-390.png'), fullPage: true })
    for (const width of [360, 390, 1280]) {
      await restoredPage.setViewportSize({ width, height: width === 1280 ? 900 : 844 })
      expect(await restoredPage.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true)
    }
    await restoredPage.setViewportSize({ width: 390, height: 844 })
    await restoredPage.getByTestId('confirm-backup-restore').check()
    await restoredPage.getByTestId('restore-personal-backup').click()
    await expect(restoredPage.getByTestId('backup-import-status')).toContainText('本机恢复已确认')

    // A successful full readback removes the pending route lock. The imported
    // content is read through the existing M1/M2/M3 screens in this fresh context.
    await restoredPage.getByRole('link', { name: '返回行旅计划' }).click()
    await expect(restoredPage.getByTestId('saved-trip-item')).toContainText('杭州')
    await restoredPage.getByTestId('open-saved-trip').click()
    await expect(restoredPage.getByTestId('offline-trip-detail')).toBeVisible()
    await expect(restoredPage.getByTestId('personal-notebook')).toContainText(SAVED_NOTE)
    await restoredPage.getByRole('link', { name: '返回离线行程列表' }).click()
    await restoredPage.goto(`${RESTORE_ORIGIN}/mobile/inbox`)
    await expect(restoredPage.getByTestId('inbox-draft-count')).toHaveText('2')
    await restoredPage.getByTestId('inbox-draft-text').click()
    await expect(restoredPage.getByTestId('saved-draft-text')).toHaveText(SAVED_DRAFT)
    await restoredPage.getByTestId('inbox-draft-images').click()
    await expect(restoredPage.getByTestId('saved-draft-images').locator('img')).toBeVisible()
    await expect.poll(() => restoredPage.getByTestId('saved-draft-images').locator('img').evaluate(image => (image as HTMLImageElement).naturalWidth)).toBe(3)
    const restoredImage = await readRestoredImageAsset(restoredPage)
    expect(restoredImage).toEqual({
      byte_size: png.byteLength,
      sha256: createHash('sha256').update(png).digest('hex')
    })

    // A later user edit must survive a same-package receipt-backed no-op.
    await restoredPage.goto(`${RESTORE_ORIGIN}/mobile/trips/${SERVER_ID}/${TRIP_ID}`)
    const notebook = restoredPage.getByTestId('personal-notebook')
    await expect(restoredPage.getByTestId('notebook-revision')).toHaveText('本机修订 1')
    await notebook.getByRole('button', { name: '新增备注', exact: true }).click()
    await restoredPage.getByTestId('notebook-text').fill(POST_RESTORE_NOTE)
    await notebook.getByRole('button', { name: '保存记录', exact: true }).click()
    await expect(restoredPage.getByTestId('notebook-revision')).toHaveText('本机修订 2')
    await expect(notebook).toContainText(POST_RESTORE_NOTE)

    await restoredPage.goto(`${RESTORE_ORIGIN}/mobile/backup`)
    await restoredPage.getByTestId('personal-backup-file').setInputFiles(downloadedPath!)
    await expect(restoredPage.getByTestId('backup-import-identical')).toBeVisible()
    await restoredPage.getByTestId('confirm-backup-restore').check()
    await restoredPage.getByTestId('restore-personal-backup').click()
    await expect(restoredPage.getByTestId('backup-import-status')).toContainText('重复导入不会覆盖后续编辑')
    await restoredPage.goto(`${RESTORE_ORIGIN}/mobile/trips/${SERVER_ID}/${TRIP_ID}`)
    await expect(restoredPage.getByTestId('notebook-revision')).toHaveText('本机修订 2')
    await expect(restoredPage.getByTestId('personal-notebook')).toContainText(SAVED_NOTE)
    await expect(restoredPage.getByTestId('personal-notebook')).toContainText(POST_RESTORE_NOTE)
    const savedNotes = restoredPage.getByTestId('trip-notebook-entries').getByTestId('notebook-entry-note')
    await expect(savedNotes).toHaveCount(2)
    await expect(savedNotes.filter({ hasText: SAVED_NOTE })).toHaveCount(1)
    await expect(savedNotes.filter({ hasText: POST_RESTORE_NOTE })).toHaveCount(1)
    await restoredPage.goto(`${RESTORE_ORIGIN}/mobile/inbox`)
    await expect(restoredPage.getByTestId('inbox-draft-count')).toHaveText('2')

    expect(restoreNetwork).toEqual([])
    expect(sourceNetwork).toEqual([])
    for (const width of [360, 390, 1280]) {
      await restoredPage.setViewportSize({ width, height: width === 1280 ? 900 : 844 })
      expect(await restoredPage.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true)
    }
    await restoredPage.screenshot({ path: testInfo.outputPath('mobile-m4-restored-1280.png'), fullPage: true })
  } finally {
    await restoredContext.close()
  }
})

async function seedSourceDevice(page: Page, snapshotWire: unknown, snapshotPayload: unknown, pngBase64: string): Promise<void> {
  const result = await page.evaluate(async ({ snapshotWire, snapshotPayload, pngBase64, savedNote, savedDraft }) => {
    const snapshotModule = await import('/src/mobile/snapshot-store.ts')
    const payload = snapshotPayload as {
      server_id: string
      trip_id: string
      trip_version_id: string
      version_no: number
      plan_hash: string
      exported_at: string
      plan: { city: string; start_date: string; end_date: string }
    }
    await snapshotModule.createSnapshotStore().save(snapshotWire as never, {
      server_id: payload.server_id,
      expected: {
        trip_id: payload.trip_id,
        trip_version_id: payload.trip_version_id,
        version_no: payload.version_no,
        plan_hash: payload.plan_hash,
        city: payload.plan.city,
        start_date: payload.plan.start_date,
        end_date: payload.plan.end_date,
        updated_at: payload.exported_at
      },
      isSessionCurrent: () => true
    })
    const notebookModule = await import('/src/mobile/notebook-service.ts')
    const notebook = await notebookModule.saveEntry(snapshotPayload as Parameters<typeof notebookModule.saveEntry>[0], {
      expected_notebook_revision: 0,
      kind: 'note',
      text: savedNote,
      anchor: { kind: 'trip', target_id: payload.trip_id, label: `${payload.plan.city}行程` }
    })
    if (!notebook.notebook || notebook.notebook.entries[0]?.text !== savedNote) throw new Error('Notebook seed did not read back')

    const inboxModule = await import('/src/mobile/inbox-service.ts')
    const textDraft = await inboxModule.createTextDraft({ text: savedDraft, purpose_hint: 'knowledge', city_hint: '杭州' })
    if (textDraft.draft.text !== savedDraft) throw new Error('Text draft seed did not read back')
    const bytes = Uint8Array.from(atob(pngBase64), character => character.charCodeAt(0))
    const image = new File([bytes], 'backup-fixture.png', { type: 'image/png' })
    const imageDraft = await inboxModule.createImageDraft({ files: [image], purpose_hint: 'knowledge', city_hint: '杭州' })
    if (imageDraft.draft.input_type !== 'images' || imageDraft.draft.images.length !== 1) throw new Error('Image draft seed did not read back')
    return { notebook: notebook.notebook.revision, textDraft: textDraft.draft.draft_id, imageDraft: imageDraft.draft.draft_id }
  }, { snapshotWire, snapshotPayload, pngBase64, savedNote: SAVED_NOTE, savedDraft: SAVED_DRAFT })
  expect(result.notebook).toBe(1)
  expect(result.textDraft).toMatch(/^[0-9a-f-]{36}$/)
  expect(result.imageDraft).toMatch(/^[0-9a-f-]{36}$/)
}

function makeSnapshotSeed(): { wire: { schema_version: 1; payload_json: string; payload_sha256: string }; payload: Record<string, unknown> } {
  const now = '2026-10-19T12:00:00Z'
  const payload: Record<string, unknown> = {
    schema_version: 1,
    server_id: SERVER_ID,
    trip_id: TRIP_ID,
    trip_version_id: VERSION_ID,
    version_no: 1,
    plan_hash: PLAN_HASH,
    trip_created_at: '2026-10-19T10:00:00Z',
    exported_at: now,
    plan: {
      city: '杭州',
      start_date: '2026-10-20',
      end_date: '2026-10-20',
      days: [{
        date: '2026-10-20',
        day_index: 0,
        description: '换机备份验收行程',
        transportation: '步行',
        accommodation: '西湖附近',
        hotel: null,
        attractions: [{ name: '浙江省博物馆', address: '杭州', location: { longitude: 120.13, latitude: 30.26 }, visit_duration: 60, description: '离线恢复样本' }],
        meals: []
      }],
      weather_info: [],
      overall_suggestions: '仅供本机备份链路验收。',
      budget: null
    },
    hotel_selection: null,
    readiness: { state: 'absent', run_id: null, trip_version_id: null, plan_hash: null, captured_at: null, items: [] },
    tickets: { state: 'absent', run_id: null, trip_version_id: null, plan_hash: null, captured_at: null, items: [] }
  }
  const payloadJson = JSON.stringify(payload)
  const digest = createHash('sha256').update(payloadJson, 'utf8').digest('hex')
  return { payload, wire: { schema_version: 1, payload_json: payloadJson, payload_sha256: digest } }
}

async function readRestoredImageAsset(page: Page): Promise<{ byte_size: number; sha256: string }> {
  return await page.evaluate(async databaseName => {
    const database = await new Promise<IDBDatabase>((resolve, reject) => {
      const opening = indexedDB.open(databaseName)
      opening.onsuccess = () => resolve(opening.result)
      opening.onerror = () => reject(opening.error || new Error('Cannot open local inbox database'))
    })
    try {
      const transaction = database.transaction('assets', 'readonly')
      const rows = await new Promise<Array<{ data: Blob }>>((resolve, reject) => {
        const result: Array<{ data: Blob }> = []
        const cursor = transaction.objectStore('assets').openCursor()
        cursor.onsuccess = () => {
          const current = cursor.result
          if (!current) { resolve(result); return }
          result.push(current.value as { data: Blob })
          current.continue()
        }
        cursor.onerror = () => reject(cursor.error || new Error('Cannot read local asset bytes'))
      })
      if (rows.length !== 1) throw new Error('Expected exactly one restored image asset')
      const bytes = await rows[0]!.data.arrayBuffer()
      const digest = await crypto.subtle.digest('SHA-256', bytes)
      const sha256 = Array.from(new Uint8Array(digest), byte => byte.toString(16).padStart(2, '0')).join('')
      return { byte_size: bytes.byteLength, sha256 }
    } finally {
      database.close()
    }
  }, 'trip-planner.mobile.inbox.v1')
}

function isBackendPath(pathname: string): boolean {
  return pathname.startsWith('/api/') || pathname === '/health' || pathname.startsWith('/health/')
}

function makePng(width: number, height: number): Buffer {
  const header = Buffer.alloc(13)
  header.writeUInt32BE(width, 0)
  header.writeUInt32BE(height, 4)
  header[8] = 8
  header[9] = 6
  const raw = Buffer.alloc((width * 4 + 1) * height)
  for (let row = 0; row < height; row += 1) {
    const rowOffset = row * (width * 4 + 1)
    raw[rowOffset] = 0
    for (let column = 0; column < width; column += 1) {
      const offset = rowOffset + 1 + column * 4
      raw[offset] = 63
      raw[offset + 1] = 102
      raw[offset + 2] = 90
      raw[offset + 3] = 255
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
