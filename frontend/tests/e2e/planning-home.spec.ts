import { expect, test } from '@playwright/test'
import type { Page, Route } from '@playwright/test'

/*
 * M6 step-4 Home integration draft. This intentionally drives only the rendered
 * page and real controls; it must not import PlanningRequestRecoveryService or
 * turn service-level tests into evidence that Home is wired.
 *
 * Run only against the isolated source QA Vite server on 5192. The suite pins
 * its own baseURL and blocks every non-QA origin. The QA Vite config's
 * fail-closed middleware remains the last guard for any unmocked API call.
 *
 * Planned Home test hooks: planning-start, planning-state,
 * planning-resend-original, planning-new-request,
 * planning-new-request-confirm, planning-recent-toggle,
 * planning-recent-request-<request_id>, planning-discard-local-marker,
 * planning-discard-local-marker-confirm, and planning-continue-trip.
 */

const QA_ORIGIN = 'http://127.0.0.1:5192'
const PENDING_STORAGE_KEY = 'trip-planner:planning-request-pending:v1'
const FIXED_NOW = '2026-10-24T00:00:00Z'

type PlanningBody = {
  city: string
  start_date: string
  end_date: string
  travel_days: number
  transportation: string
  accommodation: string
  preferences: string[]
  free_text_input: string
}

type RequestStatus = 'queued' | 'running' | 'succeeded' | 'failed' | 'interrupted' | 'cancelled'

type RequestSummary = Omit<PlanningBody, 'free_text_input'>

type RequestDTO = {
  schema_version: 1
  request_id: string
  job_id: string
  status: RequestStatus
  server_id: string
  request_hash: string
  request_summary: RequestSummary
  planning_run_id: string | null
  trip_id: string | null
  trip_version_id: string | null
  version_no: number | null
  result_available: boolean
  error_code: string | null
  created_at: string
  updated_at: string
  started_at: string | null
  finished_at: string | null
}

const initialSummary: RequestSummary = {
  city: '杭州',
  start_date: '2026-11-01',
  end_date: '2026-11-01',
  travel_days: 1,
  transportation: '公共交通',
  accommodation: '经济型酒店',
  preferences: [],
}

const initialBody: PlanningBody = {
  ...initialSummary,
  free_text_input: '仅留在本次页面内存的额外要求',
}

function requestDTO(
  body: PlanningBody,
  status: RequestStatus = 'queued',
  overrides: Partial<Omit<RequestDTO, 'request_summary'>> & { request_summary?: Partial<RequestSummary> } = {},
): RequestDTO {
  const succeeded = status === 'succeeded'
  const started = status !== 'queued'
  const summary: RequestSummary = {
    city: body.city,
    start_date: body.start_date,
    end_date: body.end_date,
    travel_days: body.travel_days,
    transportation: body.transportation,
    accommodation: body.accommodation,
    preferences: [...body.preferences],
  }
  const { request_summary: summaryOverrides, ...overridesWithoutSummary } = overrides
  return {
    schema_version: 1,
    request_id: 'home-request-1',
    job_id: 'home-job-1',
    status,
    server_id: 'home-server-1',
    request_hash: 'b'.repeat(64),
    planning_run_id: started ? 'home-run-1' : null,
    trip_id: succeeded ? 'home-trip-1' : null,
    trip_version_id: succeeded ? 'home-version-1' : null,
    version_no: succeeded ? 1 : null,
    result_available: succeeded,
    error_code: status === 'failed' ? 'planning_failed' : null,
    created_at: FIXED_NOW,
    updated_at: FIXED_NOW,
    started_at: started ? FIXED_NOW : null,
    finished_at: succeeded || status === 'failed' || status === 'interrupted' || status === 'cancelled'
      ? FIXED_NOW
      : null,
    ...overridesWithoutSummary,
    request_summary: { ...summary, ...summaryOverrides },
  }
}

function tripResponse(tripId = 'home-trip-1') {
  return {
    success: true,
    message: '规划已保存',
    trip_id: tripId,
    data: {
      city: '杭州',
      start_date: '2026-11-01',
      end_date: '2026-11-01',
      days: [],
      weather_info: [],
      overall_suggestions: '隔离浏览器测试行程',
    },
    planning: {
      status: 'success',
      legacy: false,
      call_budget: 0,
      calls_used: 0,
      sources: [],
      trip_version_id: 'home-version-1',
    },
    hotel_selection: null,
  }
}

type RecordedPost = { key: string; body: PlanningBody }
type HarnessCall = { method: string; pathname: string; search: string }
type PlanningHarness = {
  calls: HarnessCall[]
  posts: RecordedPost[]
  byKeyReads: number
  statusReads: string[]
  recentReads: number
  resultReads: string[]
  recentRequests: RequestDTO[]
  latest: RequestDTO | null
  create: (route: Route, body: PlanningBody, key: string) => Promise<void>
  byKey: (route: Route) => Promise<void>
  readStatus: (route: Route, requestId: string) => Promise<void>
  readRecent: (route: Route) => Promise<void>
  readResult: (route: Route, requestId: string) => Promise<void>
}

async function fulfillJson(route: Route, value: unknown, status = 200): Promise<void> {
  await route.fulfill({ status, contentType: 'application/json', json: value })
}

async function installPlanningHarness(page: Page): Promise<PlanningHarness> {
  const harness: PlanningHarness = {
    calls: [],
    posts: [],
    byKeyReads: 0,
    statusReads: [],
    recentReads: 0,
    resultReads: [],
    recentRequests: [],
    latest: null,
    create: async (route, body) => {
      const created = requestDTO(body)
      harness.latest = created
      await fulfillJson(route, created, 202)
    },
    byKey: async route => {
      if (harness.latest) await fulfillJson(route, harness.latest)
      else await fulfillJson(route, { detail: { error_code: 'not_found', message: '未找到这条规划请求' } }, 404)
    },
    readStatus: async (route, requestId) => {
      if (harness.latest?.request_id === requestId) await fulfillJson(route, harness.latest)
      else await fulfillJson(route, { detail: { error_code: 'not_found', message: '未找到这条规划请求' } }, 404)
    },
    readRecent: async route => fulfillJson(route, {
      schema_version: 1,
      requests: harness.recentRequests,
      limit: 10,
    }),
    readResult: async (route, requestId) => {
      harness.resultReads.push(requestId)
      await fulfillJson(route, tripResponse(harness.latest?.trip_id || 'home-trip-1'))
    },
  }

  await page.route('**/api/trip/plan-requests**', async route => {
    const request = route.request()
    const url = new URL(request.url())
    harness.calls.push({ method: request.method(), pathname: url.pathname, search: url.search })

    if (request.method() === 'POST' && url.pathname === '/api/trip/plan-requests') {
      const body = request.postDataJSON() as PlanningBody
      const key = request.headers()['idempotency-key'] || ''
      harness.posts.push({ key, body })
      await harness.create(route, body, key)
      return
    }
    if (request.method() === 'GET' && url.pathname === '/api/trip/plan-requests/by-key') {
      harness.byKeyReads += 1
      await harness.byKey(route)
      return
    }
    if (request.method() === 'GET' && url.pathname === '/api/trip/plan-requests') {
      harness.recentReads += 1
      await harness.readRecent(route)
      return
    }
    const resultMatch = url.pathname.match(/^\/api\/trip\/plan-requests\/([^/]+)\/result$/)
    if (request.method() === 'GET' && resultMatch) {
      await harness.readResult(route, decodeURIComponent(resultMatch[1]!))
      return
    }
    const statusMatch = url.pathname.match(/^\/api\/trip\/plan-requests\/([^/]+)$/)
    if (request.method() === 'GET' && statusMatch) {
      const requestId = decodeURIComponent(statusMatch[1]!)
      harness.statusReads.push(requestId)
      await harness.readStatus(route, requestId)
      return
    }
    await fulfillJson(route, { detail: { error_code: 'not_found', message: '未找到这条规划请求' } }, 404)
  })

  return harness
}

function observeApi(page: Page): HarnessCall[] {
  const calls: HarnessCall[] = []
  page.on('request', request => {
    try {
      const url = new URL(request.url())
      if (url.origin === QA_ORIGIN && (url.pathname === '/health' || url.pathname.startsWith('/api/'))) {
        calls.push({ method: request.method(), pathname: url.pathname, search: url.search })
      }
    } catch { /* Ignore non-URL browser request data. */ }
  })
  return calls
}

async function fillHomeForm(page: Page): Promise<void> {
  await page.getByPlaceholder('例如: 北京').fill(initialBody.city)
  const selectedDate = page.locator('.ant-picker-dropdown:visible td[title="2026-11-01"]')
  await page.getByLabel('开始日期').click()
  await expect(selectedDate).toBeVisible()
  await selectedDate.click()
  await expect(selectedDate).toBeHidden()
  await page.getByLabel('结束日期').click()
  await expect(selectedDate).toBeVisible()
  await selectedDate.click()
  await page.getByPlaceholder(/额外要求/).fill(initialBody.free_text_input)
}

async function submitPlanning(page: Page): Promise<void> {
  await page.getByTestId('planning-start').click()
}

async function readPendingMarker(page: Page): Promise<string | null> {
  return page.evaluate(storageKey => window.localStorage.getItem(storageKey), PENDING_STORAGE_KEY)
}

async function seedPendingMarker(page: Page, request: RequestDTO, key = 'layout-key'): Promise<void> {
  await page.addInitScript(({ storageKey, record }) => {
    window.localStorage.setItem(storageKey, JSON.stringify(record))
  }, {
    storageKey: PENDING_STORAGE_KEY,
    record: {
      schema_version: 1,
      key,
      request_id: request.request_id,
      server_id: request.server_id,
      request_summary: request.request_summary,
      saved_at: FIXED_NOW,
    },
  })
}

test.use({ baseURL: QA_ORIGIN })

test.beforeEach(async ({ page }) => {
  // Keep the date picker on the fixture's month; real polling timers still run.
  await page.clock.setFixedTime(new Date(FIXED_NOW))
  await page.route('**/*', route => {
    const requestUrl = new URL(route.request().url())
    return requestUrl.origin === QA_ORIGIN ? route.continue() : route.abort('blockedbyclient')
  })
  await page.route('**/api/auth/session', route => fulfillJson(route, { authenticated: true }))
  await page.route('**/health', route => fulfillJson(route, {
    status: 'ok',
    service: 'trip-planner',
    version: 'home-e2e',
    capabilities: { trip_plan_async: true },
  }))
})

test('accepted POST with a lost reply is recovered after an actual reload with exactly one POST', async ({ page }) => {
  const calls = observeApi(page)
  const api = await installPlanningHarness(page)
  api.create = async (route, body) => {
    api.latest = requestDTO(body)
    await route.abort('failed')
  }

  await page.goto('/')
  await fillHomeForm(page)
  await submitPlanning(page)
  await expect(page.getByTestId('planning-state')).toContainText(/结果.*未知|尚未确认/)
  expect(api.posts).toHaveLength(1)
  expect(api.posts[0]?.body.free_text_input).toBe(initialBody.free_text_input)
  const firstMarker = await readPendingMarker(page)
  expect(firstMarker).toContain(api.posts[0]!.key)
  expect(firstMarker).not.toContain(initialBody.free_text_input)

  await page.reload()
  await expect(page.getByTestId('planning-state')).toContainText(/排队|处理中/)
  expect(api.byKeyReads).toBe(1)
  expect(api.posts).toHaveLength(1)
  expect(calls.filter(call => call.method === 'POST' && call.pathname === '/api/trip/plan')).toHaveLength(0)
  expect(api.recentReads).toBe(0)
})

test('real queued-to-succeeded polling shows the exact-result source and waits for the continue link click', async ({ page }, testInfo) => {
  const pageErrors: string[] = []
  page.on('pageerror', error => pageErrors.push(`${error.name}: ${error.message}`))
  const api = await installPlanningHarness(page)
  const calls = observeApi(page)
  api.readStatus = async (route, requestId) => {
    api.latest = requestDTO(initialBody, 'succeeded', {
      request_id: requestId,
      trip_id: 'home-trip-1',
      trip_version_id: 'home-version-1',
      version_no: 1,
      result_available: true,
    })
    await fulfillJson(route, api.latest)
  }
  await page.route('**/api/trips/home-trip-1', route => fulfillJson(route, tripResponse()))

  await page.goto('/')
  await fillHomeForm(page)
  await submitPlanning(page)
  const continueLink = page.getByTestId('planning-continue-trip')
  await expect.poll(() => api.statusReads).toHaveLength(1)
  expect(await readPendingMarker(page)).toContain('home-request-1')
  await expect(continueLink).toBeVisible()
  await expect(continueLink).toHaveAttribute('href', '/trips/home-trip-1')
  await expect(page.getByText(/本次规划生成的原始行程版本（第 1 版）/)).toBeVisible()
  await expect.poll(() => api.resultReads).toHaveLength(1)
  expect(api.resultReads).toEqual(['home-request-1'])
  expect(page.url()).toBe(`${QA_ORIGIN}/`)

  for (const width of [360, 390, 1280]) {
    await page.setViewportSize({ width, height: width === 1280 ? 900 : 800 })
    await page.screenshot({ path: testInfo.outputPath(`home-complete-${width}.png`), fullPage: true })
  }

  // Keep a short observation window longer than the retired 500ms fake-progress
  // navigation so this catches automatic redirects after rendering success.
  await page.waitForTimeout(650)
  expect(page.url()).toBe(`${QA_ORIGIN}/`)
  await continueLink.click()
  await expect(page).toHaveURL(`${QA_ORIGIN}/trips/home-trip-1`)
  expect(calls.filter(call => call.method === 'POST' && call.pathname === '/api/trip/plan')).toHaveLength(0)
  expect(pageErrors).toEqual([])
})

test('a result 401 keeps the marker and can continue checking the same request after reauthentication', async ({ page }) => {
  const calls = observeApi(page)
  const api = await installPlanningHarness(page)
  let resultAttempt = 0
  api.create = async (route, body) => {
    api.latest = requestDTO(body, 'succeeded', {
      trip_id: 'home-trip-1',
      trip_version_id: 'home-version-1',
      version_no: 1,
      result_available: true,
    })
    await fulfillJson(route, api.latest, 202)
  }
  api.readStatus = async route => fulfillJson(route, api.latest!)
  api.readResult = async (route, requestId) => {
    api.resultReads.push(requestId)
    resultAttempt += 1
    if (resultAttempt === 1) {
      await fulfillJson(route, { detail: { error_code: 'login_required', message: '请重新登录' } }, 401)
      return
    }
    await fulfillJson(route, tripResponse('home-trip-1'))
  }

  await page.goto('/')
  await fillHomeForm(page)
  await submitPlanning(page)
  await expect(page).toHaveURL(/\/login(?:\?|$)/)
  const markerAfter401 = await readPendingMarker(page)
  expect(markerAfter401).toContain('home-request-1')
  expect(api.posts).toHaveLength(1)

  // Simulate the user's completed login and opening the protected Home again.
  await page.goto('/')
  await expect(page.getByTestId('planning-continue-trip')).toBeVisible()
  expect(api.resultReads).toEqual(['home-request-1', 'home-request-1'])
  expect(api.posts).toHaveLength(1)
  expect(calls.filter(call => call.method === 'POST' && call.pathname === '/api/trip/plan')).toHaveLength(0)
})

test('leaving Home aborts an in-flight poll and a late reply cannot navigate or replace the current page', async ({ page }) => {
  const api = await installPlanningHarness(page)
  let releaseStatus = () => {}
  api.readStatus = async (route, requestId) => {
    await new Promise<void>(release => { releaseStatus = release })
    try { await fulfillJson(route, api.latest || requestDTO(initialBody, 'running', { request_id: requestId })) }
    catch { /* The route may already have been aborted by Home disposal. */ }
  }

  await page.goto('/')
  await fillHomeForm(page)
  await submitPlanning(page)
  await expect.poll(() => api.statusReads).toHaveLength(1)
  await page.getByRole('link', { name: '知识收件箱' }).click()
  await expect(page).toHaveURL(`${QA_ORIGIN}/knowledge`)
  releaseStatus()
  await expect(page).toHaveURL(`${QA_ORIGIN}/knowledge`)
  expect(await readPendingMarker(page)).not.toBeNull()
  expect(api.posts).toHaveLength(1)
})

test('unknown or unreachable health fails closed without sync fallback or a planning POST', async ({ page }) => {
  const calls = observeApi(page)
  const api = await installPlanningHarness(page)
  let healthReads = 0
  await page.route('**/health', route => {
    healthReads += 1
    if (healthReads === 1) {
      return fulfillJson(route, {
        status: 'ok',
        service: 'trip-planner',
        version: 'qa',
        capabilities: { trip_plan_async: 'true' },
      })
    }
    return route.abort('failed')
  })

  await page.goto('/')
  await fillHomeForm(page)
  await submitPlanning(page)
  await expect(page.getByTestId('planning-state')).toContainText(/无法确认|稍后再查|检查连接/)
  await submitPlanning(page)
  await expect(page.getByTestId('planning-state')).toContainText(/无法确认|稍后再查|检查连接/)
  expect(api.posts).toHaveLength(0)
  expect(await readPendingMarker(page)).toBeNull()
  expect(calls.some(call => call.method === 'POST' && call.pathname === '/api/trip/plan')).toBe(false)

  const healthCallsBeforeStorageFailure = calls.filter(call => call.pathname === '/health').length
  await page.addInitScript(() => {
    Object.defineProperty(window, 'localStorage', {
      configurable: true,
      get() { throw new DOMException('browser storage blocked', 'SecurityError') },
    })
  })
  await page.reload()
  await expect(page.getByRole('heading', { name: /把想去的地方/ })).toBeVisible()
  await expect(page.getByTestId('planning-state')).toContainText(/无法读取本机恢复信息|无法安全/)
  await expect(page.getByTestId('planning-start')).toBeDisabled()
  expect(api.posts).toHaveLength(0)
  expect(calls.filter(call => call.pathname === '/health')).toHaveLength(healthCallsBeforeStorageFailure)
  expect(calls.some(call => call.method === 'POST' && call.pathname === '/api/trip/plan')).toBe(false)
})

test('worker-disabled health blocks submission while a missing capability field keeps legacy compatibility', async ({ page }) => {
  const calls = observeApi(page)
  const api = await installPlanningHarness(page)
  let healthReads = 0
  await page.route('**/health', route => {
    healthReads += 1
    return healthReads === 1
      ? fulfillJson(route, { status: 'ok', service: 'trip-planner', version: 'qa', capabilities: { trip_plan_async: false } })
      : fulfillJson(route, { status: 'ok', service: 'trip-planner', version: 'legacy', capabilities: {} })
  })
  await page.route('**/api/trip/plan', route => fulfillJson(route, tripResponse('legacy-trip')))
  await page.route('**/api/trips/legacy-trip', route => fulfillJson(route, tripResponse('legacy-trip')))

  await page.goto('/')
  await fillHomeForm(page)
  await submitPlanning(page)
  await expect(page.getByTestId('planning-state')).toContainText(/当前服务.*未启用|暂不可用/)
  expect(api.posts).toHaveLength(0)
  expect(calls.some(call => call.method === 'POST' && call.pathname === '/api/trip/plan')).toBe(false)

  await submitPlanning(page)
  await expect.poll(() => calls.filter(call => call.method === 'POST' && call.pathname === '/api/trip/plan')).toHaveLength(1)
  expect(api.posts).toHaveLength(0)
  expect(calls.filter(call => call.method === 'POST' && call.pathname === '/api/trip/plan')).toHaveLength(1)
  const legacyContinueLink = page.getByTestId('planning-continue-trip')
  await expect(legacyContinueLink).toHaveAttribute('href', '/trips/legacy-trip')
  await legacyContinueLink.click()
  await expect(page).toHaveURL(`${QA_ORIGIN}/trips/legacy-trip`)
})

test('explicit same-key replay resends the frozen original body, not edited form values', async ({ page }) => {
  const calls = observeApi(page)
  const api = await installPlanningHarness(page)
  api.create = async (route, body) => {
    if (api.posts.length === 1) {
      api.latest = requestDTO(body)
      await route.abort('failed')
      return
    }
    await fulfillJson(route, api.latest || requestDTO(body), 202)
  }

  await page.goto('/')
  await fillHomeForm(page)
  await submitPlanning(page)
  await expect(page.getByTestId('planning-state')).toContainText(/结果.*未知|尚未确认/)
  const originalMarker = await readPendingMarker(page)
  expect(originalMarker).toBeTruthy()
  expect(api.posts).toHaveLength(1)

  const newRequestButton = page.getByTestId('planning-new-request')
  await expect(newRequestButton).toHaveText('新建另一份规划')
  await newRequestButton.click()
  const confirmation = page.getByRole('dialog')
  await expect(confirmation).toContainText('不会删除已保存的行程')
  await expect(confirmation).toContainText('不会取消电脑上的请求')
  await expect(confirmation).toContainText('只清除此浏览器里的恢复提示')
  await expect(confirmation).toContainText('新提交会使用新的请求编号')
  await page.getByRole('button', { name: '返回核对' }).click()
  expect(await readPendingMarker(page)).toBe(originalMarker)
  expect(api.posts).toHaveLength(1)
  await expect(page.getByTestId('planning-resend-original')).toBeVisible()

  await page.getByPlaceholder('例如: 北京').fill('南京')
  await page.getByPlaceholder(/额外要求/).fill('用户后来编辑的新要求')
  await page.getByTestId('planning-resend-original').click()

  await expect.poll(() => api.posts).toHaveLength(2)
  expect(api.posts[1]?.key).toBe(api.posts[0]?.key)
  expect(api.posts[1]?.body).toEqual(api.posts[0]?.body)
  expect(api.posts[1]?.body.city).toBe(initialBody.city)
  expect(api.posts[1]?.body.free_text_input).toBe(initialBody.free_text_input)
  expect(await readPendingMarker(page)).not.toContain(initialBody.free_text_input)
  expect(calls.filter(call => call.method === 'POST' && call.pathname === '/api/trip/plan')).toHaveLength(0)
})

test('a completed request can open another plan without deleting its saved trip', async ({ page }) => {
  const api = await installPlanningHarness(page)
  api.create = async (route, body) => {
    const completed = requestDTO(body, 'succeeded', { request_id: 'old-completed-request' })
    api.latest = completed
    await fulfillJson(route, completed, 202)
  }

  await page.goto('/')
  await fillHomeForm(page)
  await submitPlanning(page)
  await expect(page.getByTestId('planning-state')).toContainText('规划已完成')
  const oldTripLink = page.getByTestId('planning-continue-trip')
  await expect(oldTripLink).toHaveAttribute('href', '/trips/home-trip-1')
  const markerBefore = await readPendingMarker(page)
  expect(markerBefore).toContain('old-completed-request')

  const newRequestButton = page.getByTestId('planning-new-request')
  await expect(newRequestButton).toHaveText('新建另一份规划')
  await newRequestButton.click()
  const confirmation = page.getByRole('dialog')
  await expect(confirmation).toContainText('不会删除已保存的行程')
  await expect(confirmation).toContainText('不会取消电脑上的请求')
  await expect(confirmation).toContainText('只清除此浏览器里的恢复提示')
  await expect(confirmation).toContainText('新提交会使用新的请求编号')
  await expect(page.getByTestId('planning-new-request-confirm')).toHaveText('清除本机提示并新建')
  await page.getByRole('button', { name: '返回核对' }).click()

  expect(await readPendingMarker(page)).toBe(markerBefore)
  await expect(page.getByTestId('planning-continue-trip')).toHaveAttribute('href', '/trips/home-trip-1')
  expect(api.posts).toHaveLength(1)
})

test('a failed request blocks a new plan until explicit local-marker acknowledgement; acknowledgement does not cancel it', async ({ page }) => {
  const calls = observeApi(page)
  const api = await installPlanningHarness(page)
  api.create = async (route, body) => {
    const created = requestDTO(body, 'queued', { request_id: `home-request-${api.posts.length}` })
    api.latest = created
    await fulfillJson(route, created, 202)
  }
  api.readStatus = async (route, requestId) => {
    api.latest = requestDTO(initialBody, 'failed', { request_id: requestId })
    await fulfillJson(route, api.latest)
  }

  await page.goto('/')
  await fillHomeForm(page)
  await submitPlanning(page)
  await expect.poll(() => api.statusReads).toHaveLength(1)
  await expect(page.getByTestId('planning-state')).toContainText(/失败|未完成/)
  await expect(page.getByTestId('planning-start')).toBeDisabled()
  const newRequestButton = page.getByTestId('planning-new-request')
  await expect(newRequestButton).toHaveText('新建另一份规划')
  await newRequestButton.click()
  const confirmation = page.getByRole('dialog')
  await expect(confirmation).toContainText('不会删除已保存的行程')
  await expect(confirmation).toContainText('不会取消电脑上的请求')
  await expect(confirmation).toContainText('只清除此浏览器里的恢复提示')
  await expect(confirmation).toContainText('新提交会使用新的请求编号')
  await expect(page.getByTestId('planning-new-request-confirm')).toHaveText('清除本机提示并新建')
  expect(api.posts).toHaveLength(1)
  await page.getByTestId('planning-new-request-confirm').click()
  expect(await readPendingMarker(page)).toBeNull()
  await expect(page.getByTestId('planning-start')).toBeEnabled()
  await submitPlanning(page)

  await expect.poll(() => api.posts).toHaveLength(2)
  expect(api.posts[1]?.key).not.toBe(api.posts[0]?.key)
  expect(api.calls.some(call => /cancel/i.test(call.pathname))).toBe(false)
  expect(calls.some(call => /cancel/i.test(call.pathname))).toBe(false)
  expect(calls.some(call => call.method === 'DELETE')).toBe(false)
  expect(calls.some(call => call.method === 'POST' && call.pathname === '/api/trip/plan')).toBe(false)
})

test('the explicit recent-requests entry can find a request after its local marker is gone', async ({ page }) => {
  const api = await installPlanningHarness(page)
  const calls = observeApi(page)
  api.recentRequests = [requestDTO(initialBody, 'running', { request_id: 'recent-request-1' })]
  api.readStatus = async (route, requestId) => {
    await fulfillJson(route, requestDTO(initialBody, 'running', { request_id: requestId }))
  }

  await page.goto('/')
  expect(api.recentReads).toBe(0)
  expect(await readPendingMarker(page)).toBeNull()
  await page.getByTestId('planning-recent-toggle').click()
  await expect(page.getByTestId('planning-recent-request-recent-request-1')).toBeVisible()
  expect(api.recentReads).toBe(1)
  expect(api.calls.find(call => call.pathname === '/api/trip/plan-requests')?.search).toContain('limit=10')
  await page.getByTestId('planning-recent-request-recent-request-1').click()
  await expect(page.getByTestId('planning-state')).toContainText(/处理中|运行中/)
  expect(api.statusReads).toEqual(['recent-request-1'])
  await page.getByTestId('planning-check-again').click()
  await expect.poll(() => api.statusReads).toHaveLength(2)
  expect(api.statusReads).toEqual(['recent-request-1', 'recent-request-1'])
  await expect(page.getByTestId('planning-start')).toBeDisabled()
  expect(api.posts).toHaveLength(0)
  expect(await readPendingMarker(page)).toBeNull()
  expect(calls.some(call => call.method === 'POST' && call.pathname === '/api/trip/plan')).toBe(false)
})

test('closing and reopening the recent list fences a late response from the earlier read', async ({ page }) => {
  const api = await installPlanningHarness(page)
  const calls = observeApi(page)
  const oldItem = requestDTO(initialBody, 'running', { request_id: 'recent-old-request' })
  const newItem = requestDTO(initialBody, 'queued', { request_id: 'recent-new-request' })
  let releaseOldRead = () => {}
  let startedOldRead = () => {}
  let finishedOldRead = () => {}
  const oldReadStarted = new Promise<void>(resolve => { startedOldRead = resolve })
  const oldReadFinished = new Promise<void>(resolve => { finishedOldRead = resolve })
  api.readRecent = async route => {
    if (api.recentReads === 1) {
      startedOldRead()
      await new Promise<void>(resolve => { releaseOldRead = resolve })
      try {
        await fulfillJson(route, { schema_version: 1, requests: [oldItem], limit: 10 })
      } finally {
        finishedOldRead()
      }
      return
    }
    await fulfillJson(route, { schema_version: 1, requests: [newItem], limit: 10 })
  }

  await page.goto('/')
  const recentToggle = page.getByTestId('planning-recent-toggle')
  await recentToggle.click()
  await oldReadStarted
  await recentToggle.click()
  await recentToggle.click()
  await expect(page.getByTestId('planning-recent-request-recent-new-request')).toBeVisible()
  releaseOldRead()
  await oldReadFinished
  await expect(page.getByTestId('planning-recent-request-recent-new-request')).toBeVisible()
  await expect(page.getByTestId('planning-recent-request-recent-old-request')).toHaveCount(0)
  expect(api.recentReads).toBe(2)
  expect(api.posts).toHaveLength(0)
  expect(calls.some(call => call.method === 'POST' && call.pathname === '/api/trip/plan')).toBe(false)
})

test('unknown local marker bytes require explicit acknowledgement and stale snapshots are never cleared', async ({ page }) => {
  const calls = observeApi(page)
  const rawBefore = '{"schema_version":99,"private_note":"keep these exact bytes"}'
  const rawAfter = '{"schema_version":98,"private_note":"changed after confirmation opened"}'
  await page.addInitScript(({ storageKey, raw }) => {
    if (window.localStorage.getItem(storageKey) === null) window.localStorage.setItem(storageKey, raw)
  }, {
    storageKey: PENDING_STORAGE_KEY,
    raw: rawBefore,
  })

  await page.goto('/')
  await expect(page.getByTestId('planning-state')).toContainText(/无法识别|需要确认/)
  await page.getByTestId('planning-discard-local-marker').click()
  await expect(page.getByTestId('planning-discard-local-marker-confirm')).toBeVisible()
  await page.evaluate(({ storageKey, raw }) => window.localStorage.setItem(storageKey, raw), {
    storageKey: PENDING_STORAGE_KEY,
    raw: rawAfter,
  })
  await page.getByTestId('planning-discard-local-marker-confirm').click()
  expect(await readPendingMarker(page)).toBe(rawAfter)

  await page.reload()
  expect(await readPendingMarker(page)).toBe(rawAfter)
  await page.getByTestId('planning-discard-local-marker').click()
  await page.getByTestId('planning-discard-local-marker-confirm').click()
  expect(await readPendingMarker(page)).toBeNull()
  expect(calls.some(call => call.method === 'POST' && call.pathname === '/api/trip/plan')).toBe(false)
  expect(calls.some(call => call.method === 'POST' && call.pathname === '/api/trip/plan-requests')).toBe(false)
})

test('Home recovery controls fit at 360px, 390px, and 1280px without horizontal overflow', async ({ page }, testInfo) => {
  const api = await installPlanningHarness(page)
  const pending = requestDTO(initialBody, 'queued', { request_id: 'layout-request-1' })
  api.readStatus = async (route, requestId) => fulfillJson(route, requestDTO(initialBody, 'queued', { request_id: requestId }))
  await seedPendingMarker(page, pending)
  await page.setViewportSize({ width: 360, height: 800 })
  await page.goto('/')
  await expect(page.getByTestId('planning-state')).toContainText(/排队|处理中/)

  for (const width of [360, 390, 1280]) {
    await page.setViewportSize({ width, height: width === 1280 ? 900 : 800 })
    await expect.poll(() => page.evaluate(() => document.documentElement.scrollWidth <= window.innerWidth)).toBe(true)
    await expect(page.getByTestId('planning-state')).toBeVisible()
    await expect(page.getByTestId('planning-start')).toBeVisible()
    await page.screenshot({ path: testInfo.outputPath(`home-pending-${width}.png`), fullPage: true })
  }

  await page.addInitScript(storageKey => window.localStorage.removeItem(storageKey), PENDING_STORAGE_KEY)
  await page.setViewportSize({ width: 390, height: 844 })
  await page.reload()
  await fillHomeForm(page)
  await submitPlanning(page)
  await expect(page.getByTestId('planning-state')).toContainText(/排队|处理中/)
  await expect(page.getByTestId('planning-state')).toBeInViewport()
})
