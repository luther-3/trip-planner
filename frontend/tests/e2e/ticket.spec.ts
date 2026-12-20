import { expect, test } from '@playwright/test'

for (const width of [360, 390, 768]) {
  test(`ticket readiness lifecycle is usable at ${width}px`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 })
    const pageErrors: string[] = []
    page.on('pageerror', error => pageErrors.push(error.message))
    await page.route('**/api/auth/session', route => route.fulfill({ json: { authenticated: true } }))
    await page.route('**/api/trips/trip-ticket/versions', route => route.fulfill({ json: [{ trip_version_id: 'v1', version_no: 1, is_current: true }] }))
    let created = false; let rerun = false; let poll = 0
    const item = { id: 'item-1', target_pointer: '/days/0/attractions/0', target_label: 'Museum', visit_date: '2026-01-01', requirement: 'unknown', real_name_status: 'unknown', release_rule: { kind: 'unknown' }, suggested_check_at: '2025-12-25T00:00:00+08:00', materials: [], status: 'unknown', checked_at: '2025-01-01T00:00:00+08:00', evidence: [] }
    await page.route('**/api/trips/trip-ticket/tickets/current', route => route.fulfill({ status: 404, json: { detail: {} } }))
    await page.route('**/api/trips/trip-ticket/ticket-runs', route => { created = true; return route.fulfill({ status: 202, json: { run_id: 'run-1', status: 'queued' } }) })
    await page.route('**/api/ticket-runs/*', route => {
      if (route.request().method() === 'POST') return route.fulfill({ json: { status: 'cancelled' } })
      poll += 1
      const status = rerun ? (poll < 4 ? 'queued' : poll < 6 ? 'running' : 'ready') : (poll < 2 ? 'queued' : poll < 3 ? 'running' : 'ready')
      return route.fulfill({ json: { id: rerun ? 'run-2' : 'run-1', trip_id: 'trip-ticket', trip_version_id: 'v1', status, items: status === 'ready' ? [{ ...item, id: rerun ? 'item-2' : 'item-1' }] : [], issues: [] } })
    })
    await page.route('**/api/ticket-review-issues**', route => route.fulfill({ json: { issues: [{ id: 'issue-1', kind: 'identity', target_pointer: '/days/0/attractions/0', status: 'open' }] } }))
    await page.route('**/api/ticket-items/item-1/evidence', route => { rerun = true; poll = 0; return route.fulfill({ json: { evidence_id: 'ev-1', rerun_id: 'run-2' } }) })
    await page.route('**/api/ticket-items/item-2/evidence', route => route.fulfill({ json: { evidence_id: 'ev-2', rerun_id: 'run-2' } }))
    await page.route('**/api/ticket-review-issues/issue-1/resolve', route => route.fulfill({ json: { status: 'resolved' } }))
    await page.route('**/api/trips/trip-ticket/readiness-runs', route => route.fulfill({ status: 202, json: { run_id: 'readiness-1', status: 'queued' } }))
    await page.goto('/trips/trip-ticket/tickets')
    await page.getByRole('button', { name: /研究预约票务/ }).click()
    await expect(page.getByText('Museum')).toBeVisible({ timeout: 10000 })
    await expect(page.getByText(/建议检查/)).toBeVisible()
    await page.getByPlaceholder('粘贴官方文本（不要包含证件号码）').fill('Museum需预约')
    await page.getByRole('button', { name: /提交证据/ }).click()
    await expect(page.getByText(/证据已保存/)).toBeVisible({ timeout: 10000 })
    await page.getByRole('button', { name: /标记已核查/ }).click()
    await page.getByRole('button', { name: /重新研究票务/ }).click()
    await expect(page.getByText('Museum')).toBeVisible({ timeout: 10000 })
    await page.getByRole('button', { name: /更新出行准备清单/ }).click()
    await expect(page).toHaveURL(/\/readiness\?run=readiness-1/)
    expect(created).toBe(true)
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true)
    expect(pageErrors).toEqual([])
  })
}

for (const [status, stateMessage] of [
  ['failed', '票务研究失败，未能生成可靠结果。你可以按当前行程版本重新研究。'],
  ['cancelled', '票务研究已取消；如仍需要，可以按当前行程版本重新研究。'],
  ['stale', '这份票务结果对应旧行程版本，不能用于当前行程。请按当前版本重新研究。'],
] as const) {
  test(`ticket ${status} run can be recovered against the current trip version`, async ({ page }) => {
    const pageErrors: string[] = []
    page.on('pageerror', error => pageErrors.push(error.message))
    await page.route('**/api/auth/session', route => route.fulfill({ json: { authenticated: true } }))
    await page.route('**/api/trips/trip-ticket/versions', route => route.fulfill({ json: [
      { trip_version_id: 'v1-old', version_no: 1, is_current: false },
      { trip_version_id: 'v2-current', version_no: 2, is_current: true },
    ] }))
    let currentReads = 0
    await page.route('**/api/trips/trip-ticket/tickets/current', route => {
      currentReads += 1
      return route.fulfill({ status: 500, json: { detail: { error_code: 'unexpected_current_request' } } })
    })

    let oldRunReads = 0
    await page.route('**/api/ticket-runs/failed-run', route => {
      oldRunReads += 1
      return route.fulfill({ json: {
        id: 'failed-run', trip_id: 'trip-ticket', trip_version_id: 'v1-old',
        audit_run_id: 'old-audit', status, items: [], issues: [],
      } })
    })
    const recoveredItem = {
      id: 'recovered-item', target_pointer: '/days/0/attractions/0', target_label: '新版本博物馆',
      visit_date: '2026-01-01', requirement: 'unknown', real_name_status: 'unknown',
      release_rule: { kind: 'unknown' }, materials: [], status: 'unknown',
      checked_at: '2026-01-01T00:00:00+08:00', evidence: [],
    }
    let recoveredRunReads = 0
    await page.route('**/api/ticket-runs/recovered-run', route => {
      recoveredRunReads += 1
      const nextStatus = recoveredRunReads === 1 ? 'queued' : recoveredRunReads === 2 ? 'running' : 'ready'
      return route.fulfill({ json: {
        id: 'recovered-run', trip_id: 'trip-ticket', trip_version_id: 'v2-current',
        audit_run_id: null, status: nextStatus,
        items: nextStatus === 'ready' ? [recoveredItem] : [], issues: [],
      } })
    })
    await page.route('**/api/ticket-review-issues**', route => route.fulfill({ json: { issues: [] } }))
    const creates: Array<{ body: Record<string, unknown>; idempotencyKey?: string }> = []
    await page.route('**/api/trips/trip-ticket/ticket-runs', route => {
      creates.push({
        body: route.request().postDataJSON() as Record<string, unknown>,
        idempotencyKey: route.request().headers()['idempotency-key'],
      })
      return route.fulfill({ status: 202, json: { run_id: 'recovered-run', status: 'queued' } })
    })

    await page.goto('/trips/trip-ticket/tickets?run=failed-run&audit=old-audit')
    await expect(page.getByTestId('ticket-run-state')).toHaveText(stateMessage)
    await expect(page.getByTestId('ticket-retry-current-version')).toBeVisible()
    // Terminal runs must not keep polling, and their failed state must come
    // from the explicit ?run detail request rather than the current endpoint.
    await page.waitForTimeout(1250)
    expect(oldRunReads).toBe(1)
    expect(currentReads).toBe(0)

    await page.getByTestId('ticket-retry-current-version').click()
    await expect(page.getByText('新版本博物馆')).toBeVisible({ timeout: 7000 })
    await expect(page).toHaveURL(/\/trips\/trip-ticket\/tickets\?run=recovered-run$/)
    expect(creates).toHaveLength(1)
    expect(creates[0].body).toEqual({ expected_trip_version_id: 'v2-current' })
    expect(creates[0].idempotencyKey).toBeTruthy()
    expect(recoveredRunReads).toBeGreaterThanOrEqual(3)
    expect(oldRunReads).toBe(1)
    expect(currentReads).toBe(0)
    expect(pageErrors).toEqual([])
  })
}

test('ticket recovery disables while creating and ignores a duplicate click', async ({ page }) => {
  await page.route('**/api/auth/session', route => route.fulfill({ json: { authenticated: true } }))
  await page.route('**/api/trips/trip-ticket/versions', route => route.fulfill({ json: [
    { trip_version_id: 'v1-current', version_no: 1, is_current: true },
  ] }))
  await page.route('**/api/ticket-runs/failed-run', route => route.fulfill({ json: {
    id: 'failed-run', trip_id: 'trip-ticket', trip_version_id: 'v1-current',
    status: 'failed', items: [], issues: [],
  } }))
  await page.route('**/api/ticket-review-issues**', route => route.fulfill({ json: { issues: [] } }))
  let createCalls = 0
  let finishCreate: (() => void) | undefined
  const createGate = new Promise<void>(resolve => { finishCreate = () => resolve() })
  await page.route('**/api/trips/trip-ticket/ticket-runs', async route => {
    createCalls += 1
    await createGate
    return route.fulfill({ status: 202, json: { run_id: 'new-run', status: 'queued' } })
  })
  await page.route('**/api/ticket-runs/new-run', route => route.fulfill({ json: {
    id: 'new-run', trip_id: 'trip-ticket', trip_version_id: 'v1-current',
    status: 'ready', items: [], issues: [],
  } }))

  await page.goto('/trips/trip-ticket/tickets?run=failed-run')
  const retry = page.getByTestId('ticket-retry-current-version')
  await retry.click()
  await expect.poll(() => createCalls).toBe(1)
  await expect(retry).toBeDisabled()
  await page.getByTestId('ticket-retry-current-version').evaluate(element => {
    element.dispatchEvent(new MouseEvent('click', { bubbles: true }))
  })
  expect(createCalls).toBe(1)
  finishCreate?.()
  await expect(page).toHaveURL(/\?run=new-run$/)
  expect(createCalls).toBe(1)
})

test('late old run response cannot replace the recovered run or restart old polling', async ({ page }) => {
  const pageErrors: string[] = []
  page.on('pageerror', error => pageErrors.push(error.message))
  await page.route('**/api/auth/session', route => route.fulfill({ json: { authenticated: true } }))
  await page.route('**/api/trips/trip-ticket/versions', route => route.fulfill({ json: [
    { trip_version_id: 'v1-old', version_no: 1, is_current: false },
    { trip_version_id: 'v2-current', version_no: 2, is_current: true },
  ] }))
  let currentReads = 0
  await page.route('**/api/trips/trip-ticket/tickets/current', route => {
    currentReads += 1
    return route.fulfill({ status: 500, json: { detail: { error_code: 'unexpected_current_request' } } })
  })
  let oldRunReads = 0
  let releaseOldRead: (() => void) | undefined
  const oldReadGate = new Promise<void>(resolve => { releaseOldRead = () => resolve() })
  await page.route('**/api/ticket-runs/old-run', async route => {
    oldRunReads += 1
    if (oldRunReads === 1) {
      return route.fulfill({ json: {
        id: 'old-run', trip_id: 'trip-ticket', trip_version_id: 'v1-old',
        status: 'ready', items: [], issues: [],
      } })
    }
    await oldReadGate
    return route.fulfill({ json: {
      id: 'old-run', trip_id: 'trip-ticket', trip_version_id: 'v1-old',
      status: 'running', items: [], issues: [],
    } })
  })
  let newRunReads = 0
  await page.route('**/api/ticket-runs/new-run', route => {
    newRunReads += 1
    return route.fulfill({ json: {
      id: 'new-run', trip_id: 'trip-ticket', trip_version_id: 'v2-current',
      status: 'ready', items: [{
        id: 'new-item', target_pointer: '/days/0/attractions/0', target_label: '当前版本景点',
        visit_date: '2026-11-01', requirement: 'unknown', real_name_status: 'unknown',
        release_rule: { kind: 'unknown' }, materials: [], status: 'unknown',
        checked_at: '2026-10-28T00:00:00+08:00', evidence: [],
      }], issues: [],
    } })
  })
  await page.route('**/api/ticket-review-issues**', route => {
    const runId = new URL(route.request().url()).searchParams.get('run_id')
    return route.fulfill({ json: { issues: runId === 'old-run' ? [
      { id: 'old-issue', kind: 'identity', target_pointer: '/days/0/attractions/0', status: 'open' },
    ] : [] } })
  })
  await page.route('**/api/ticket-review-issues/old-issue/resolve', route => route.fulfill({ json: { status: 'resolved' } }))
  let createCalls = 0
  await page.route('**/api/trips/trip-ticket/ticket-runs', route => {
    createCalls += 1
    expect(route.request().postDataJSON()).toEqual({ expected_trip_version_id: 'v2-current' })
    return route.fulfill({ status: 202, json: { run_id: 'new-run', status: 'queued' } })
  })

  await page.goto('/trips/trip-ticket/tickets?run=old-run&audit=old-audit')
  await expect(page.getByRole('button', { name: /标记已核查/ })).toBeVisible()
  await page.getByRole('button', { name: /标记已核查/ }).click()
  await expect.poll(() => oldRunReads).toBe(2)
  await page.getByTestId('ticket-rerun').click()
  await expect(page).toHaveURL(/\/trips\/trip-ticket\/tickets\?run=new-run$/)
  await expect(page.getByText('当前版本景点')).toBeVisible()

  releaseOldRead?.()
  await page.waitForTimeout(1300)
  await expect(page).toHaveURL(/\/trips\/trip-ticket\/tickets\?run=new-run$/)
  await expect(page.getByText('当前版本景点')).toBeVisible()
  expect(newRunReads).toBe(1)
  expect(oldRunReads).toBe(2)
  expect(currentReads).toBe(0)
  expect(createCalls).toBe(1)
  expect(pageErrors).toEqual([])
})

test('ticket recovery reports a conflict and a network failure in Chinese', async ({ page }) => {
  await page.route('**/api/auth/session', route => route.fulfill({ json: { authenticated: true } }))
  await page.route('**/api/trips/trip-ticket/versions', route => route.fulfill({ json: [
    { trip_version_id: 'v2-current', version_no: 2, is_current: true },
  ] }))
  await page.route('**/api/ticket-runs/failed-run', route => route.fulfill({ json: {
    id: 'failed-run', trip_id: 'trip-ticket', trip_version_id: 'v1-old',
    status: 'failed', items: [], issues: [],
  } }))
  await page.route('**/api/ticket-review-issues**', route => route.fulfill({ json: { issues: [] } }))
  let failMode: 'conflict' | 'unprocessable' | 'rate-limit' | 'network' = 'conflict'
  let createCalls = 0
  await page.route('**/api/trips/trip-ticket/ticket-runs', route => {
    createCalls += 1
    if (failMode === 'network') return route.abort()
    if (failMode === 'unprocessable') {
      return route.fulfill({ status: 422, json: { detail: { error_code: 'ticket_invalid', message: 'raw server detail must not be shown' } } })
    }
    if (failMode === 'rate-limit') {
      return route.fulfill({ status: 429, json: { detail: { error_code: 'too_many_requests' } } })
    }
    return route.fulfill({ status: 409, json: { detail: { error_code: 'ticket_version_conflict' } } })
  })

  await page.goto('/trips/trip-ticket/tickets?run=failed-run&audit=old-audit')
  await page.getByTestId('ticket-retry-current-version').click()
  await expect(page.getByTestId('ticket-action-error')).toContainText('行程版本已变化')
  await expect(page).toHaveURL(/run=failed-run&audit=old-audit/)

  failMode = 'unprocessable'
  await page.getByTestId('ticket-retry-current-version').click()
  await expect(page.getByTestId('ticket-action-error')).toContainText('请求未能完成（422）')
  await expect(page.getByTestId('ticket-action-error')).not.toContainText('raw server detail')

  failMode = 'rate-limit'
  await page.getByTestId('ticket-retry-current-version').click()
  await expect(page.getByTestId('ticket-action-error')).toContainText('请求过于频繁')

  failMode = 'network'
  await page.getByTestId('ticket-retry-current-version').click()
  await expect(page.getByTestId('ticket-action-error')).toContainText('网络连接失败')
  await expect(page.getByTestId('ticket-action-error')).not.toContainText('Network Error')
  expect(createCalls).toBe(4)
  await expect(page).toHaveURL(/run=failed-run&audit=old-audit/)
})

test('ticket recovery does not guess the current version when none is marked current', async ({ page }) => {
  await page.route('**/api/auth/session', route => route.fulfill({ json: { authenticated: true } }))
  await page.route('**/api/trips/trip-ticket/versions', route => route.fulfill({ json: [
    { trip_version_id: 'v1-old', version_no: 1, is_current: false },
  ] }))
  await page.route('**/api/ticket-runs/failed-run', route => route.fulfill({ json: {
    id: 'failed-run', trip_id: 'trip-ticket', trip_version_id: 'v1-old',
    status: 'failed', items: [], issues: [],
  } }))
  await page.route('**/api/ticket-review-issues**', route => route.fulfill({ json: { issues: [] } }))
  let createCalls = 0
  await page.route('**/api/trips/trip-ticket/ticket-runs', route => {
    createCalls += 1
    return route.fulfill({ status: 202, json: { run_id: 'should-not-exist', status: 'queued' } })
  })

  await page.goto('/trips/trip-ticket/tickets?run=failed-run')
  await page.getByTestId('ticket-retry-current-version').click()
  await expect(page.getByTestId('ticket-action-error')).toContainText('无法确认当前行程版本')
  expect(createCalls).toBe(0)
  await expect(page).toHaveURL(/run=failed-run$/)
})

test('expired ticket facts remain visibly unknown and hide prior official times', async ({ page }) => {
  await page.route('**/api/auth/session', route => route.fulfill({ json: { authenticated: true } }))
  await page.route('**/api/trips/trip-ticket/tickets/current', route => route.fulfill({ json: {
    id: 'current-expired-run', trip_id: 'trip-ticket', trip_version_id: 'v1',
    status: 'partial', issues: [],
    items: [{
      id: 'expired-ticket-item', target_pointer: '/days/0/attractions/0', target_label: '旧票务资料景点',
      visit_date: '2026-11-01', requirement: 'unknown', real_name_status: 'unknown',
      release_rule: { kind: 'daily_release', daily_time: '09:00' },
      official_open_at: '2026-10-01T09:00:00+08:00',
      official_deadline: '2026-10-31T23:59:00+08:00',
      suggested_check_at: '2026-10-20T09:00:00+08:00',
      materials: [], status: 'unknown', stored_status: 'confirmed',
      is_expired: true, valid_until: '2026-10-01T00:00:00+08:00',
      checked_at: '2026-09-01T00:00:00+08:00', evidence: [],
    }],
  } }))
  await page.route('**/api/ticket-review-issues**', route => route.fulfill({ json: { issues: [] } }))

  await page.goto('/trips/trip-ticket/tickets')
  await expect(page.getByTestId('ticket-evidence-expired')).toContainText('这条信息的核查有效期已过')
  await expect(page.getByTestId('ticket-item-status')).toHaveText('状态未知')
  await expect(page.getByText(/官方开放：/)).toHaveCount(0)
  await expect(page.getByText(/官方截止：/)).toHaveCount(0)
  await expect(page.getByText(/放票时间：/)).toHaveCount(0)
  await expect(page.getByText(/建议检查/)).toHaveCount(0)
  await expect(page.getByText(/confirmed/)).toHaveCount(0)
})
