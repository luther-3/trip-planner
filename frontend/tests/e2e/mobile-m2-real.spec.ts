import { createHash } from 'node:crypto'
import { realFixture } from '../real-fixture.ts'
import { connect as connectTcp } from 'node:net'
import { expect, test, type Page } from '@playwright/test'

// M2 runs against the M1 real-HTTP fixture: isolated SQLite/mobile routers on
// 8137 and an existing production-dist asset listener on 8138. No Native app,
// Worker, Provider, formal trip, or production backend is involved.
const { baseURL: API_ORIGIN } = realFixture('m2')
const ASSET_ORIGIN = 'http://127.0.0.1:8138'
const QA_PASSWORD = 'm1-isolated-qa-password'
const SNAPSHOT_DB = 'trip-planner.mobile.snapshots.v1'
const NOTEBOOK_DB = 'trip-planner.mobile.notebooks.v1'

interface M1StoredRecord {
  storage_schema_version: number
  saved_at: string
  wire: { schema_version: number; payload_json: string; payload_sha256: string }
}

interface NotebookStoredRecord {
  storage_schema_version: number
  saved_at: string
  wire: { schema_version: number; payload_json: string; payload_sha256: string }
}

interface ReceiptStoredRecord {
  storage_schema_version: number
  receipt: {
    schema_version: number
    receipt_id: string
    server_id: string
    trip_id: string
    notebook_id: string
    revision: number
    payload_sha256: string
    received_at: string
    status: 'stored'
  }
}

interface IndexedRow<T> {
  key: string
  value: T
}

interface RealReceipt {
  schema_version: number
  receipt_id: string
  server_id: string
  trip_id: string
  notebook_id: string
  revision: number
  payload_sha256: string
  received_at: string
  status: 'stored'
}

test('M2 notebook edits persist offline and explicit backup returns an idempotent receipt without covering newer edits', async ({ page, request }, testInfo) => {
  test.setTimeout(180_000)
  await page.setViewportSize({ width: 390, height: 844 })
  const context = page.context()
  const mobileCalls: string[] = []
  const offlineCalls: string[] = []
  page.on('request', browserRequest => {
    const url = new URL(browserRequest.url())
    if (url.origin === API_ORIGIN && url.pathname.startsWith('/api/mobile/')) mobileCalls.push(`${browserRequest.method()} ${url.pathname}`)
  })

  let apiStopped = false
  let assetsStopped = false
  let apiOffline = false
  let backupPosts = 0
  let receiptGets = 0
  let firstCommittedReceipt: RealReceipt | null = null
  let retryReceipt: RealReceipt | null = null
  let heldReceipt: RealReceipt | null = null
  let signalHeldCommit!: () => void
  let releaseHeldResponse!: () => void
  const heldCommit = new Promise<void>(resolve => { signalHeldCommit = resolve })
  const heldGate = new Promise<void>(resolve => { releaseHeldResponse = resolve })
  const apiRequestsAfterStop: string[] = []

  try {
    await page.goto(`${ASSET_ORIGIN}/mobile`)
    await page.getByLabel('电脑地址').fill(API_ORIGIN)
    await page.getByLabel('电脑端共享密码').fill(QA_PASSWORD)
    await page.getByRole('button', { name: '连接电脑', exact: true }).click()
    await expect(page.getByTestId('connection-state')).toHaveText('已连接')
    await page.getByRole('button', { name: '查看电脑行程', exact: true }).click()
    const firstRemoteTrip = page.getByTestId('remote-trips').getByTestId('computer-trip-item').filter({ hasText: '电脑版本 1' })
    await expect(firstRemoteTrip).toBeVisible()
    await firstRemoteTrip.getByRole('button', { name: '保存到手机', exact: true }).click()
    await expect(page.getByTestId('saved-trip-item')).toContainText('版本 1')
    await page.getByTestId('open-saved-trip').click()
    await expect(page).toHaveURL(/\/mobile\/trips\/[0-9a-f-]+\/[0-9a-f-]+$/i)

    const m1Before = await readIdbStore<M1StoredRecord>(page, SNAPSHOT_DB, 'snapshots')
    expect(m1Before).toHaveLength(1)
    const m1RecordV1 = m1Before[0]!.value
    const m1PayloadV1 = JSON.parse(m1RecordV1.wire.payload_json) as {
      server_id: string
      trip_id: string
      trip_version_id: string
      plan_hash: string
      version_no: number
      readiness: { items: Array<{ id: string; title: string; progress: string }> }
    }
    expect(m1PayloadV1.version_no).toBe(1)
    expect(createHash('sha256').update(m1RecordV1.wire.payload_json, 'utf8').digest('hex')).toBe(m1RecordV1.wire.payload_sha256)
    const readinessItem = m1PayloadV1.readiness.items[0]!
    expect(readinessItem.title).toBe('QA准备事项·随身证件')
    expect(readinessItem.progress).toBe('pending')

    // A trip-level note and one readiness-linked todo are explicit local writes.
    await page.getByRole('button', { name: '新增备注', exact: true }).click()
    await page.getByTestId('notebook-text').fill('M2行程备注：出发前确认回程交通。')
    await expect(page.getByTestId('notebook-unsaved')).toBeVisible()
    await page.getByRole('button', { name: '新增待办', exact: true }).click()
    await expect(page.getByTestId('notebook-text')).toHaveValue('M2行程备注：出发前确认回程交通。')
    await expect(page.getByTestId('notebook-status')).toContainText('已有输入尚未保存')
    await page.getByRole('button', { name: '保存记录', exact: true }).click()
    await expect(page.getByTestId('notebook-status')).toContainText('已保存在本机修订 1')
    await expect(page.getByTestId('trip-notebook-entries')).toContainText('M2行程备注：出发前确认回程交通。')

    await page.getByRole('button', { name: '新增待办', exact: true }).click()
    await page.getByTestId('notebook-anchor').selectOption({ label: `准备事项：${readinessItem.title}` })
    await page.getByTestId('notebook-text').fill('出发前带好证件')
    await page.getByRole('button', { name: '保存记录', exact: true }).click()
    await expect(page.getByTestId('notebook-status')).toContainText('已保存在本机修订 2')
    const personalReadyCheckbox = page.getByTestId('readiness-personal-checkbox').first()
    await expect(personalReadyCheckbox).not.toBeChecked()
    await personalReadyCheckbox.check()
    await expect(personalReadyCheckbox).toBeChecked()
    await expect(page.getByText('电脑下载状态：待处理', { exact: true })).toBeVisible()
    await expect(page.getByTestId('notebook-status')).toContainText('个人标记已保存在本机')
    const markedRows = await readIdbStore<NotebookStoredRecord>(page, NOTEBOOK_DB, 'notebooks')
    expect(JSON.parse(latestNotebook(markedRows).wire.payload_json)).toMatchObject({ revision: 3 })
    await page.screenshot({ path: testInfo.outputPath('m2-online-notebook.png'), fullPage: true })

    await page.getByRole('button', { name: '新增备注', exact: true }).click()
    await page.getByTestId('notebook-text').fill('这段输入暂不保存，应阻止切换来源。')
    await page.getByRole('link', { name: '返回离线行程列表' }).click()
    await expect(page).toHaveURL(/\/mobile\/trips\//)
    await expect(page.getByTestId('notebook-status')).toContainText('有尚未保存的输入')
    await expect(page.getByTestId('notebook-text')).toHaveValue('这段输入暂不保存，应阻止切换来源。')
    await page.getByRole('button', { name: '取消输入' }).click()
    await page.getByRole('link', { name: '返回离线行程列表' }).click()
    await expect(page).toHaveURL(/\/mobile$/)

    const notebookRowsV1 = await readIdbStore<NotebookStoredRecord>(page, NOTEBOOK_DB, 'notebooks')
    expect(notebookRowsV1).toHaveLength(3)
    const notebookV1 = latestNotebook(notebookRowsV1)
    const notebookPayloadV1 = JSON.parse(notebookV1.wire.payload_json) as {
      server_id: string
      trip_id: string
      trip_version_id: string
      revision: number
      entries: Array<{ id: string; kind: string; text: string; completed: boolean; anchor: { kind: string; target_id: string }; source_trip_version_id: string; source_plan_hash: string }>
    }
    expect(notebookPayloadV1.revision).toBe(3)
    expect(notebookPayloadV1.entries.filter(entry => !entry.completed || entry.kind === 'note')).toHaveLength(1)
    expect(notebookPayloadV1.entries.find(entry => entry.text === '出发前带好证件')).toMatchObject({
      completed: true,
      anchor: { kind: 'readiness', target_id: readinessItem.id },
      source_trip_version_id: m1PayloadV1.trip_version_id,
      source_plan_hash: m1PayloadV1.plan_hash
    })

    // Close/reopen a real Page in the same BrowserContext. The data comes from
    // the separate notebook IndexedDB, not the original Vue component memory.
    const reopenedV1 = await context.newPage()
    const v1ReloadNetwork: string[] = []
    reopenedV1.on('request', browserRequest => {
      const url = new URL(browserRequest.url())
      if (isBackendPath(url.pathname)) v1ReloadNetwork.push(`${url.origin}${url.pathname}`)
    })
    await context.route('**/*', async route => {
      const url = new URL(route.request().url())
      if (isBackendPath(url.pathname)) {
        v1ReloadNetwork.push(`${url.origin}${url.pathname}`)
        await route.abort()
      } else {
        await route.continue()
      }
    })
    await reopenedV1.goto(`${ASSET_ORIGIN}/mobile/trips/${m1PayloadV1.server_id}/${m1PayloadV1.trip_id}`)
    await expect(reopenedV1.getByTestId('trip-notebook-entries')).toContainText('M2行程备注：出发前确认回程交通。')
    await expect(reopenedV1.getByTestId('personal-readiness-marks')).toContainText('出发前带好证件')
    await expect(reopenedV1.getByTestId('readiness-personal-checkbox').first()).toBeChecked()
    expect(v1ReloadNetwork).toEqual([])
    await reopenedV1.close()
    // Remove the cold-open route so this original paired Page can fetch its v2.
    await context.unrouteAll()

    const advancedResponse = await request.post(`${API_ORIGIN}/__fixture/advance`)
    expect(advancedResponse.ok()).toBe(true)
    const advanced = await advancedResponse.json() as { version_no: number }
    expect(advanced.version_no).toBe(2)
    await page.getByRole('button', { name: '查看电脑行程', exact: true }).click()
    const secondRemoteTrip = page.getByTestId('remote-trips').getByTestId('computer-trip-item').filter({ hasText: '电脑版本 2' })
    await expect(secondRemoteTrip).toBeVisible()
    await secondRemoteTrip.getByRole('button', { name: '保存到手机', exact: true }).click()
    await expect(page.getByTestId('saved-trip-item')).toContainText('版本 2')
    await page.getByTestId('open-saved-trip').click()
    await expect(page.getByText('M2行程备注：出发前确认回程交通。', { exact: true })).toBeVisible()
    await expect(page.getByTestId('old-version-notes')).toContainText('出发前带好证件')
    await expect(page.getByTestId('personal-readiness-marks')).toContainText('当前快照没有对应的准备事项')
    await expect(page.getByTestId('readiness-personal-checkbox')).toHaveCount(0)

    // Editing the old readiness item keeps its v1 anchor; M2 backup later makes
    // the server independently validate that the historical source still exists.
    await page.getByTestId('old-version-notes').getByRole('button', { name: '编辑', exact: true }).click()
    await page.getByTestId('notebook-text').fill('出发前带好证件（保留旧版关联）')
    await page.getByRole('button', { name: '保存记录', exact: true }).click()
    await expect(page.getByTestId('notebook-status')).toContainText('已保存在本机修订 4')
    const afterV2Edit = latestNotebook(await readIdbStore<NotebookStoredRecord>(page, NOTEBOOK_DB, 'notebooks'))
    const afterV2Payload = JSON.parse(afterV2Edit.wire.payload_json) as { revision: number; entries: Array<{ text: string; source_trip_version_id: string; source_plan_hash: string }> }
    expect(afterV2Payload.entries.find(entry => entry.text === '出发前带好证件（保留旧版关联）')).toMatchObject({
      source_trip_version_id: m1PayloadV1.trip_version_id,
      source_plan_hash: m1PayloadV1.plan_hash
    })

    await context.route('**/*', async route => {
      const url = new URL(route.request().url())
      const method = route.request().method()
      if (apiOffline && isBackendPath(url.pathname)) {
        apiRequestsAfterStop.push(`${url.origin}${url.pathname}`)
        await route.abort()
        return
      }
      const isNotebookPost = url.origin === API_ORIGIN && method === 'POST' && url.pathname.includes('/notebooks/') && !url.pathname.endsWith('/receipt')
      if (isNotebookPost) {
        backupPosts += 1
        if (backupPosts === 1) {
          const committed = await route.fetch()
          firstCommittedReceipt = await committed.json() as RealReceipt
          await route.abort('failed')
          return
        }
        if (backupPosts === 2) {
          const response = await route.fetch()
          retryReceipt = await response.json() as RealReceipt
          await route.fulfill({ response })
          return
        }
        if (backupPosts === 3) {
          const response = await route.fetch()
          heldReceipt = await response.json() as RealReceipt
          signalHeldCommit()
          await heldGate
          await route.fulfill({ response })
          return
        }
      }
      if (url.origin === API_ORIGIN && method === 'GET' && url.pathname.endsWith('/receipt') && receiptGets === 0) {
        receiptGets += 1
        await route.abort('failed')
        return
      }
      await route.continue()
    })

    const backupButton = page.getByTestId('backup-notebook')
    await expect(backupButton).toBeEnabled()
    await backupButton.click()
    await expect(page.getByTestId('notebook-status')).toContainText('没有取得电脑持久回执')
    expect(firstCommittedReceipt).toMatchObject({ revision: 4, status: 'stored' })
    const firstBackupStateResponse = await request.get(`${API_ORIGIN}/__fixture/notebook-state`)
    expect(firstBackupStateResponse.ok()).toBe(true)
    const firstBackupState = await firstBackupStateResponse.json() as { backups: Array<{ revision: number; receipt_id: string }>; backup_count: number; job_count: number; worker_started: boolean; providers_instantiated: boolean }
    expect(firstBackupState).toMatchObject({ backup_count: 1, job_count: 0, worker_started: false, providers_instantiated: false })
    expect(firstBackupState.backups[0]).toMatchObject({ revision: 4, receipt_id: firstCommittedReceipt!.receipt_id })
    expect(await readIdbStore<ReceiptStoredRecord>(page, NOTEBOOK_DB, 'receipts')).toHaveLength(0)

    await backupButton.click()
    await expect(page.getByTestId('notebook-status')).toContainText('电脑已保存当前个人记录修订 4')
    expect(retryReceipt?.receipt_id).toBe(firstCommittedReceipt?.receipt_id)
    const retryStateResponse = await request.get(`${API_ORIGIN}/__fixture/notebook-state`)
    const retryState = await retryStateResponse.json() as { backups: Array<{ revision: number; receipt_id: string }>; backup_count: number }
    expect(retryState.backup_count).toBe(1)
    expect(retryState.backups[0]?.receipt_id).toBe(firstCommittedReceipt?.receipt_id)

    // Start backup N=5, let the isolated API commit it, then edit N+1 locally
    // before the delayed HTTP acknowledgement returns.
    await page.getByRole('button', { name: '新增备注', exact: true }).click()
    await page.getByTestId('notebook-text').fill('版本二新增：备份前的本机记录。')
    await page.getByRole('button', { name: '保存记录', exact: true }).click()
    await expect(page.getByTestId('notebook-revision')).toContainText('本机修订 5')
    await backupButton.click()
    await heldCommit
    expect(heldReceipt).toMatchObject({ revision: 5, status: 'stored' })
    const stateDuringHoldResponse = await request.get(`${API_ORIGIN}/__fixture/notebook-state`)
    const storedDuringHold = await stateDuringHoldResponse.json() as { backups: Array<{ revision: number }>; backup_count: number }
    expect(storedDuringHold.backup_count).toBe(2)
    expect(storedDuringHold.backups.map(row => row.revision)).toEqual([4, 5])

    await page.getByRole('button', { name: '新增备注', exact: true }).click()
    await page.getByTestId('notebook-text').fill('备份等待期间新增：仍属于未备份修订。')
    await page.getByRole('button', { name: '保存记录', exact: true }).click()
    await expect(page.getByTestId('notebook-revision')).toContainText('本机修订 6')
    releaseHeldResponse()
    await expect(page.getByTestId('notebook-status')).toContainText('电脑已保存较早的修订 5')
    await expect(page.getByTestId('notebook-backup')).toContainText('本机当前修订 6 尚未备份')

    const apiStopResponse = await request.post(`${API_ORIGIN}/__fixture/stop-api`)
    expect(apiStopResponse.ok()).toBe(true)
    apiStopped = true
    apiOffline = true
    const apiUrl = new URL(API_ORIGIN)
    await expect.poll(() => tcpListenerClosed(apiUrl.hostname, Number(apiUrl.port)), { timeout: 5_000, intervals: [50, 100, 250] }).toBe(true)

    await page.getByRole('button', { name: '新增备注', exact: true }).click()
    await page.getByTestId('notebook-text').fill('电脑停机后继续保存的本机记录。')
    await page.getByRole('button', { name: '保存记录', exact: true }).click()
    await expect(page.getByTestId('notebook-revision')).toContainText('本机修订 7')

    // Final cold Page uses the same persistent BrowserContext after API stop.
    const offlinePage = await context.newPage()
    offlinePage.setDefaultTimeout(15_000)
    offlinePage.on('request', browserRequest => {
      const url = new URL(browserRequest.url())
      if (isBackendPath(url.pathname)) apiRequestsAfterStop.push(`${url.origin}${url.pathname}`)
    })
    await offlinePage.setViewportSize({ width: 390, height: 844 })
    await offlinePage.goto(`${ASSET_ORIGIN}/mobile`)
    await expect(offlinePage.getByTestId('saved-trip-item')).toContainText('版本 2')
    await offlinePage.getByTestId('open-saved-trip').click()
    await expect(offlinePage.getByTestId('trip-notebook-entries')).toContainText('M2行程备注：出发前确认回程交通。')
    await expect(offlinePage.getByTestId('trip-notebook-entries')).toContainText('版本二新增：备份前的本机记录。')
    await expect(offlinePage.getByTestId('trip-notebook-entries')).toContainText('备份等待期间新增：仍属于未备份修订。')
    await expect(offlinePage.getByTestId('trip-notebook-entries')).toContainText('电脑停机后继续保存的本机记录。')
    await expect(offlinePage.getByTestId('old-version-notes')).toContainText('出发前带好证件（保留旧版关联）')
    await expect(offlinePage.getByTestId('notebook-backup')).toContainText('电脑已保存修订 5；本机当前修订 7 尚未备份')
    expect(apiRequestsAfterStop).toEqual([])
    await offlinePage.screenshot({ path: testInfo.outputPath('m2-offline-notebook.png'), fullPage: true })

    const notebookRows = await readIdbStore<NotebookStoredRecord>(offlinePage, NOTEBOOK_DB, 'notebooks')
    expect(notebookRows.length).toBeGreaterThanOrEqual(7)
    const finalNotebook = latestNotebook(notebookRows)
    const finalPayload = JSON.parse(finalNotebook.wire.payload_json) as {
      revision: number
      entries: Array<{ text: string; source_trip_version_id: string; source_plan_hash: string; anchor: { kind: string; target_id: string }; completed: boolean }>
    }
    expect(finalPayload.revision).toBe(7)
    expect(finalPayload.entries.find(entry => entry.text === '出发前带好证件（保留旧版关联）')).toMatchObject({
      source_trip_version_id: m1PayloadV1.trip_version_id,
      source_plan_hash: m1PayloadV1.plan_hash,
      anchor: { kind: 'readiness', target_id: readinessItem.id },
      completed: true
    })
    const receiptRows = await readIdbStore<ReceiptStoredRecord>(offlinePage, NOTEBOOK_DB, 'receipts')
    expect(receiptRows).toHaveLength(2)
    const localReceipts = receiptRows.map(row => row.value.receipt).sort((left, right) => left.revision - right.revision)
    expect(localReceipts.map(receipt => receipt.revision)).toEqual([4, 5])
    expect(localReceipts[0]!.receipt_id).toBe(firstCommittedReceipt?.receipt_id)
    expect(localReceipts[1]!.receipt_id).toBe(heldReceipt?.receipt_id)

    const finalM1 = await readIdbStore<M1StoredRecord>(offlinePage, SNAPSHOT_DB, 'snapshots')
    expect(finalM1).toHaveLength(2)
    const currentV1 = finalM1.find(row => {
      const wirePayload = JSON.parse(row.value.wire.payload_json) as { trip_version_id: string }
      return wirePayload.trip_version_id === m1PayloadV1.trip_version_id
    })
    expect(currentV1?.value).toEqual(m1RecordV1)
    expect(finalM1.every(row => createHash('sha256').update(row.value.wire.payload_json, 'utf8').digest('hex') === row.value.wire.payload_sha256)).toBe(true)

  } finally {
    releaseHeldResponse()
    if (!apiStopped) {
      try {
        const response = await request.post(`${API_ORIGIN}/__fixture/stop-api`, { timeout: 3_000 })
        apiStopped = response.ok()
      } catch { /* Listener may already have been stopped. */ }
    }
    if (!assetsStopped) {
      try {
        const response = await request.post(`${ASSET_ORIGIN}/__fixture/stop-assets`, { timeout: 3_000 })
        assetsStopped = response.ok()
      } catch { /* Listener may already have been stopped. */ }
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

async function readIdbStore<T>(page: Page, databaseName: string, storeName: string): Promise<Array<IndexedRow<T>>> {
  return page.evaluate(async ({ databaseName, storeName }) => {
    const databases = await indexedDB.databases()
    if (!databases.some(database => database.name === databaseName)) throw new Error('Expected persistent store is missing')
    const database = await new Promise<IDBDatabase>((resolve, reject) => {
      const request = indexedDB.open(databaseName)
      request.onsuccess = () => resolve(request.result)
      request.onerror = () => reject(request.error)
    })
    if (!database.objectStoreNames.contains(storeName)) {
      database.close()
      throw new Error(`Expected store ${storeName} is missing`)
    }
    return new Promise<Array<IndexedRow<T>>>((resolve, reject) => {
      const transaction = database.transaction(storeName, 'readonly')
      const request = transaction.objectStore(storeName).openCursor()
      const rows: Array<IndexedRow<T>> = []
      request.onsuccess = () => {
        const cursor = request.result
        if (!cursor) return
        rows.push({ key: String(cursor.key), value: cursor.value as T })
        cursor.continue()
      }
      request.onerror = () => reject(request.error)
      transaction.oncomplete = () => {
        database.close()
        resolve(rows)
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
  }, { databaseName, storeName })
}

function latestNotebook(rows: Array<IndexedRow<NotebookStoredRecord>>): NotebookStoredRecord {
  const candidates = rows.map(row => row.value).sort((left, right) => {
    const l = JSON.parse(left.wire.payload_json) as { revision: number }
    const r = JSON.parse(right.wire.payload_json) as { revision: number }
    return l.revision - r.revision
  })
  const latest = candidates.at(-1)
  if (!latest) throw new Error('No notebook revision was persisted')
  return latest
}
