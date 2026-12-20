import { writeFile } from 'node:fs/promises'
import { expect, test } from '@playwright/test'
import type { BrowserContext, Route } from '@playwright/test'
import { realFixture } from '../real-fixture.ts'

/*
 * M6 step-5 real HTTP/SQLite/shared-worker browser integration.
 *
 * Start backend/tests/planning_m6_real_server.py separately after the final
 * frontend dist exists. This spec never starts a server and never mocks or
 * fulfills an API response. Its one business-network interception is the
 * first plan-request POST: route.fetch sends that request to the real app,
 * then the browser-facing reply is aborted only after QA state proves the
 * request is durable and the gated local Fake Planner is running.
 *
 * The fixture uses a local Fake Planner, not an LLM or external Provider.
 */

const { baseURL: QA_ORIGIN } = realFixture('m6')
const PENDING_STORAGE_KEY = 'trip-planner:planning-request-pending:v1'
const QA_PASSWORD = 'm6-isolated-qa-password'
const FREE_TEXT_SENTINEL = 'M6_FREE_TEXT_SENTINEL_NEVER_PERSIST_7Q9F'
const FAKE_SUGGESTIONS = 'M6隔离Fake Planner的固定原始结果'
const ADVANCED_SUGGESTIONS = 'M6隔离夹具创建的后续当前子版本'
const UUID_PATTERN = /^[0-9a-f]{8}-[0-9a-f]{4}-[1-8][0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$/i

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

type PlanningRequestDTO = {
  schema_version: 1
  request_id: string
  job_id: string
  status: 'queued' | 'running' | 'succeeded' | 'failed' | 'interrupted' | 'cancelled'
  server_id: string
  request_hash: string
  request_summary: Omit<PlanningBody, 'free_text_input'>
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

type QaRequestRow = {
  request_id: string
  job_id: string
  planning_run_id: string | null
  status: string
  trip_id: string | null
  trip_version_id: string | null
  private_input_cleared: boolean
  started_at: string | null
  finished_at: string | null
  run_status: string | null
  run_trip_id: string | null
  run_trip_version_id: string | null
  bound_version_no: number | null
  result_created_by_job_id: string | null
  result_run_id: string | null
  current_version_id: string | null
}

type QaState = {
  schema_version: 1
  counts: {
    planning_requests: number
    trip_plan_jobs: number
    trips: number
    trip_versions: number
    planning_runs: number
  }
  worker_is_running: boolean
  planner: {
    factory_calls: number
    planner_calls: number
    last_run_id: string | null
    gate_entered: boolean
    gate_released: boolean
    planner_mode: 'local_fake'
  }
  isolation_audit: {
    formal_file_attempts: number
    external_connect_attempts: number
  }
  requests: QaRequestRow[]
  integrity_check: string
  foreign_key_violations: unknown[]
}

type PlanData = {
  city: string
  start_date: string
  end_date: string
  days: Array<{
    date: string
    day_index: number
    attractions: Array<{ name: string }>
  }>
  overall_suggestions: string
}

type TripPlanResponse = {
  success: boolean
  trip_id: string
  data: PlanData
  planning: {
    status: string
    run_id: string
    trip_version_id: string
  }
}

type BrowserApiCall = {
  method: string
  pathname: string
  search: string
  idempotencyKey: string | undefined
}

function localIsoDate(value: Date): string {
  const year = value.getFullYear()
  const month = String(value.getMonth() + 1).padStart(2, '0')
  const day = String(value.getDate()).padStart(2, '0')
  return `${year}-${month}-${day}`
}

function chooseTwoFutureDates(): { startDate: string; endDate: string } {
  const start = new Date()
  start.setDate(start.getDate() + 2)
  let end = new Date(start)
  end.setDate(end.getDate() + 1)

  // Keep the two dates in one calendar month so only one month advance can be
  // needed when a date picker opens on the current month near month-end.
  if (start.getMonth() !== end.getMonth()) {
    start.setFullYear(start.getFullYear(), start.getMonth() + 1, 1)
    end = new Date(start)
    end.setDate(end.getDate() + 1)
  }

  return { startDate: localIsoDate(start), endDate: localIsoDate(end) }
}

async function selectVisibleCalendarDate(page: import('@playwright/test').Page, label: string, isoDate: string): Promise<void> {
  await page.getByLabel(label).click()

  const popup = page.locator('.ant-picker-dropdown:visible')
  await expect(popup).toHaveCount(1)
  let dateCell = popup.locator(`td[title="${isoDate}"]`)
  const visibleDateCount = await dateCell.count()
  if (visibleDateCount === 0) {
    const nextMonth = popup.locator('.ant-picker-header-next-btn')
    await expect(nextMonth).toHaveCount(1)
    await nextMonth.click()
    dateCell = popup.locator(`td[title="${isoDate}"]`)
  }

  await expect(dateCell).toBeVisible()
  await expect(dateCell).toHaveCount(1)
  await dateCell.click()
  await expect(popup).toBeHidden()
}

async function installSameOriginBoundary(context: BrowserContext): Promise<string[]> {
  const blockedExternalOrigins: string[] = []
  await context.route('**/*', async route => {
    const url = new URL(route.request().url())
    if (url.origin !== QA_ORIGIN) {
      blockedExternalOrigins.push(url.origin)
      await route.abort('blockedbyclient')
      return
    }
    await route.continue()
  })
  return blockedExternalOrigins
}

function observeBrowserApi(context: BrowserContext): {
  calls: BrowserApiCall[]
  resultResponses: Array<Promise<TripPlanResponse>>
} {
  const calls: BrowserApiCall[] = []
  const resultResponses: Array<Promise<TripPlanResponse>> = []
  context.on('request', request => {
    const url = new URL(request.url())
    if (url.origin === QA_ORIGIN && (url.pathname === '/health' || url.pathname.startsWith('/api/'))) {
      calls.push({
        method: request.method(),
        pathname: url.pathname,
        search: url.search,
        idempotencyKey: request.headers()['idempotency-key'],
      })
    }
  })
  context.on('response', response => {
    const url = new URL(response.url())
    if (response.request().method() === 'GET'
      && url.origin === QA_ORIGIN
      && /^\/api\/trip\/plan-requests\/[^/]+\/result$/.test(url.pathname)) {
      resultResponses.push(response.json() as Promise<TripPlanResponse>)
    }
  })
  return { calls, resultResponses }
}

async function readQaState(context: BrowserContext): Promise<QaState> {
  const response = await context.request.get(`${QA_ORIGIN}/api/__qa/state`, { timeout: 10_000 })
  expect(response.status()).toBe(200)
  expect(response.headers()['cache-control']).toContain('no-store')
  return response.json() as Promise<QaState>
}

async function readTripPlanResponse(
  context: BrowserContext,
  path: string,
  expectNoStore = true,
): Promise<TripPlanResponse> {
  const response = await context.request.get(`${QA_ORIGIN}${path}`, { timeout: 10_000 })
  expect(response.status()).toBe(200)
  if (expectNoStore) expect(response.headers()['cache-control']).toContain('no-store')
  return response.json() as Promise<TripPlanResponse>
}

test('real Home submit recovers the accepted request, reads its immutable result, and continues to the newer current version', async ({ page, context }, testInfo) => {
  test.setTimeout(180_000)
  const blockedExternalOrigins = await installSameOriginBoundary(context)
  const browser = observeBrowserApi(context)
  const browserPlanPosts: Array<{ key: string; body: PlanningBody }> = []
  const browserPageErrors: string[] = []
  let acceptedDTO: PlanningRequestDTO | null = null

  // This is the only business request interception in the spec. route.fetch
  // reaches the actual 8146 app; no route.fulfill is used anywhere here.
  await context.route('**/api/trip/plan-requests', async (route: Route) => {
    const request = route.request()
    if (request.method() !== 'POST') {
      await route.continue()
      return
    }

    const key = request.headers()['idempotency-key'] || ''
    const body = request.postDataJSON() as PlanningBody
    browserPlanPosts.push({ key, body })
    if (browserPlanPosts.length !== 1) {
      // Unexpected retries remain real HTTP requests; only the first reply is
      // intentionally lost by this test.
      await route.continue()
      return
    }

    try {
      expect(key).toMatch(/^[A-Za-z0-9._:-]{8,128}$/)
      expect(body.travel_days).toBe(2)
      expect(body.free_text_input).toBe(FREE_TEXT_SENTINEL)
      const response = await route.fetch({ maxRedirects: 0, maxRetries: 0 })
      expect(response.status()).toBe(202)
      expect(response.headers()['cache-control']).toContain('no-store')
      acceptedDTO = await response.json() as PlanningRequestDTO
      expect(acceptedDTO.schema_version).toBe(1)
      expect(acceptedDTO.request_id).toMatch(UUID_PATTERN)
      expect(acceptedDTO.job_id).toMatch(UUID_PATTERN)
      expect(JSON.stringify(acceptedDTO)).not.toContain(FREE_TEXT_SENTINEL)

      await expect.poll(async () => (await readQaState(context)).planner.gate_entered, {
        timeout: 30_000,
        intervals: [100, 250, 500, 1_000],
      }).toBe(true)
    } finally {
      await route.abort('failed').catch(() => undefined)
    }
  })

  page.on('pageerror', error => {
    browserPageErrors.push(`${error.name}: ${error.message}`)
  })

  await page.goto('/')
  await expect(page.getByRole('heading', { name: '访问旅行助手' })).toBeVisible()
  await page.getByLabel('共享密码').fill(QA_PASSWORD)
  const loginResponsePromise = page.waitForResponse(response => {
    const url = new URL(response.url())
    return response.request().method() === 'POST'
      && url.origin === QA_ORIGIN
      && url.pathname === '/api/auth/login'
  })
  const loginButton = page.locator('.login-card form button[type="submit"]')
  await expect(loginButton).toHaveCount(1)
  await loginButton.click()
  const loginResponse = await loginResponsePromise
  expect(loginResponse.status()).toBe(200)
  await expect(page.getByTestId('planning-start')).toBeVisible()

  const sessionCookie = (await context.cookies(QA_ORIGIN)).find(cookie => cookie.name === 'trip_session')
  expect(sessionCookie).toBeDefined()
  expect(sessionCookie?.httpOnly).toBe(true)
  expect(sessionCookie?.secure).toBe(false)
  expect(sessionCookie?.sameSite).toBe('Strict')

  const cleanState = await readQaState(context)
  expect(cleanState.counts).toEqual({
    planning_requests: 0,
    trip_plan_jobs: 0,
    trips: 0,
    trip_versions: 0,
    planning_runs: 0,
  })
  expect(cleanState.worker_is_running).toBe(true)
  expect(cleanState.planner.factory_calls).toBe(0)
  expect(cleanState.planner.planner_calls).toBe(0)
  expect(cleanState.isolation_audit).toEqual({ formal_file_attempts: 0, external_connect_attempts: 0 })
  expect(cleanState.integrity_check).toBe('ok')
  expect(cleanState.foreign_key_violations).toEqual([])

  const dates = chooseTwoFutureDates()
  const expectedBody: PlanningBody = {
    city: '杭州',
    start_date: dates.startDate,
    end_date: dates.endDate,
    travel_days: 2,
    transportation: '公共交通',
    accommodation: '经济型酒店',
    preferences: [],
    free_text_input: FREE_TEXT_SENTINEL,
  }

  await page.getByPlaceholder('例如: 北京').fill(expectedBody.city)
  await selectVisibleCalendarDate(page, '开始日期', expectedBody.start_date)
  await selectVisibleCalendarDate(page, '结束日期', expectedBody.end_date)
  await expect(page.locator('.days-value')).toHaveText('2')
  await page.getByPlaceholder(/额外要求/).fill(FREE_TEXT_SENTINEL)
  await page.getByTestId('planning-start').click()

  await expect(page.getByTestId('planning-state')).toContainText(/结果尚未确认|结果.*未知/)
  expect(browserPlanPosts).toHaveLength(1)
  expect(browserPlanPosts[0]?.body).toEqual(expectedBody)
  expect(acceptedDTO).not.toBeNull()

  const firstAccepted = acceptedDTO as PlanningRequestDTO
  expect(firstAccepted.request_summary).toEqual({
    city: expectedBody.city,
    start_date: expectedBody.start_date,
    end_date: expectedBody.end_date,
    travel_days: 2,
    transportation: expectedBody.transportation,
    accommodation: expectedBody.accommodation,
    preferences: [],
  })

  const firstMarkerRaw = await page.evaluate(storageKey => window.localStorage.getItem(storageKey), PENDING_STORAGE_KEY)
  expect(firstMarkerRaw).not.toBeNull()
  expect(firstMarkerRaw).toContain(browserPlanPosts[0]!.key)
  expect(firstMarkerRaw).not.toContain(FREE_TEXT_SENTINEL)
  const firstMarker = JSON.parse(firstMarkerRaw!) as { key: string; request_id: string | null }
  expect(Object.keys(firstMarker).sort()).toEqual([
    'key',
    'request_id',
    'schema_version',
    'server_id',
    'request_summary',
    'saved_at',
  ].sort())
  expect(firstMarker.key).toBe(browserPlanPosts[0]?.key)
  expect(firstMarker.request_id).toBeNull()

  const enteredState = await readQaState(context)
  const enteredRequest = enteredState.requests.find(item => item.request_id === firstAccepted.request_id)
  expect(enteredState.counts).toEqual({
    planning_requests: 1,
    trip_plan_jobs: 1,
    trips: 0,
    trip_versions: 0,
    planning_runs: 1,
  })
  expect(enteredState.worker_is_running).toBe(true)
  expect(enteredState.planner).toMatchObject({
    factory_calls: 1,
    planner_calls: 1,
    gate_entered: true,
    gate_released: false,
    planner_mode: 'local_fake',
  })
  expect(enteredRequest).toMatchObject({
    request_id: firstAccepted.request_id,
    job_id: firstAccepted.job_id,
    status: 'leased',
    private_input_cleared: false,
    run_status: 'running',
  })
  expect(enteredRequest?.planning_run_id).toMatch(UUID_PATTERN)
  expect(enteredState.planner.last_run_id).toBe(enteredRequest?.planning_run_id)
  expect(enteredState.isolation_audit).toEqual({ formal_file_attempts: 0, external_connect_attempts: 0 })
  expect(enteredState.integrity_check).toBe('ok')
  expect(enteredState.foreign_key_violations).toEqual([])

  // A new Page in the same authenticated BrowserContext proves the local
  // marker is enough to find the already-accepted request by its original key.
  const recoveredPage = await context.newPage()
  recoveredPage.on('pageerror', error => {
    browserPageErrors.push(`${error.name}: ${error.message}`)
  })
  await recoveredPage.goto(QA_ORIGIN)
  await expect(recoveredPage.getByTestId('planning-state')).toContainText(/排队中|处理中/)
  await expect.poll(() => browser.calls.filter(call => call.method === 'GET'
    && call.pathname === '/api/trip/plan-requests/by-key')).toHaveLength(1)
  const byKeyCall = browser.calls.find(call => call.method === 'GET'
    && call.pathname === '/api/trip/plan-requests/by-key')
  expect(byKeyCall?.idempotencyKey).toBe(browserPlanPosts[0]?.key)
  expect(browserPlanPosts).toHaveLength(1)

  const recoveredMarkerRaw = await recoveredPage.evaluate(storageKey => window.localStorage.getItem(storageKey), PENDING_STORAGE_KEY)
  expect(recoveredMarkerRaw).not.toBeNull()
  expect(recoveredMarkerRaw).not.toContain(FREE_TEXT_SENTINEL)
  const recoveredMarker = JSON.parse(recoveredMarkerRaw!) as { key: string; request_id: string | null }
  expect(Object.keys(recoveredMarker).sort()).toEqual([
    'key',
    'request_id',
    'schema_version',
    'server_id',
    'request_summary',
    'saved_at',
  ].sort())
  expect(recoveredMarker.key).toBe(browserPlanPosts[0]?.key)
  expect(recoveredMarker.request_id).toBe(firstAccepted.request_id)

  // Force an actual browser-level reload after key recovery. Home now resumes
  // by the real request UUID and continues status polling without another POST.
  await recoveredPage.reload()
  await expect(recoveredPage.getByTestId('planning-state')).toContainText(/排队中|处理中/)
  expect(browserPlanPosts).toHaveLength(1)

  const release = await context.request.post(`${QA_ORIGIN}/api/__qa/planner/release`, {
    headers: { Origin: QA_ORIGIN },
    timeout: 10_000,
  })
  expect(release.status()).toBe(200)
  expect((await release.json() as { released: boolean }).released).toBe(true)

  const continueLink = recoveredPage.getByTestId('planning-continue-trip')
  await expect(continueLink).toBeVisible({ timeout: 120_000 })
  await expect(recoveredPage.getByTestId('planning-state')).toContainText('已完成')
  await expect(recoveredPage.getByText(/本次规划生成的原始行程版本（第 1 版）/)).toBeVisible()
  expect(await recoveredPage.url()).toBe(`${QA_ORIGIN}/`)

  const completedDTOResponse = await context.request.get(
    `${QA_ORIGIN}/api/trip/plan-requests/${encodeURIComponent(firstAccepted.request_id)}`,
    { timeout: 10_000 },
  )
  expect(completedDTOResponse.status()).toBe(200)
  const completedDTO = await completedDTOResponse.json() as PlanningRequestDTO
  expect(completedDTO).toMatchObject({
    request_id: firstAccepted.request_id,
    job_id: firstAccepted.job_id,
    status: 'succeeded',
    version_no: 1,
    result_available: true,
  })
  expect(completedDTO.planning_run_id).toMatch(UUID_PATTERN)
  expect(completedDTO.trip_id).toMatch(UUID_PATTERN)
  expect(completedDTO.trip_version_id).toMatch(UUID_PATTERN)
  await expect(continueLink).toHaveAttribute('href', `/trips/${completedDTO.trip_id}`)

  const resultPath = `/api/trip/plan-requests/${encodeURIComponent(completedDTO.request_id)}/result`
  const originalResult = await readTripPlanResponse(context, resultPath)
  expect(originalResult).toMatchObject({
    success: true,
    trip_id: completedDTO.trip_id,
    planning: {
      run_id: completedDTO.planning_run_id,
      status: 'success',
      trip_version_id: completedDTO.trip_version_id,
    },
  })
  expect(originalResult.data).toMatchObject({
    city: expectedBody.city,
    start_date: expectedBody.start_date,
    end_date: expectedBody.end_date,
    overall_suggestions: FAKE_SUGGESTIONS,
  })
  expect(originalResult.data.days).toHaveLength(2)
  expect(originalResult.data.days.map(day => day.date)).toEqual([
    expectedBody.start_date,
    expectedBody.end_date,
  ])
  expect(originalResult.data.days.map(day => day.day_index)).toEqual([0, 1])
  expect(originalResult.data.days.map(day => day.attractions.map(attraction => attraction.name))).toEqual([
    ['M6隔离Fake景点1'],
    ['M6隔离Fake景点2'],
  ])

  const completedState = await readQaState(context)
  const completedRow = completedState.requests.find(item => item.request_id === completedDTO.request_id)
  expect(completedState.counts).toEqual({
    planning_requests: 1,
    trip_plan_jobs: 1,
    trips: 1,
    trip_versions: 1,
    planning_runs: 1,
  })
  expect(completedRow).toMatchObject({
    request_id: completedDTO.request_id,
    job_id: completedDTO.job_id,
    planning_run_id: completedDTO.planning_run_id,
    status: 'succeeded',
    trip_id: completedDTO.trip_id,
    trip_version_id: completedDTO.trip_version_id,
    private_input_cleared: true,
    run_status: 'success',
    run_trip_id: completedDTO.trip_id,
    run_trip_version_id: completedDTO.trip_version_id,
    bound_version_no: 1,
    result_created_by_job_id: completedDTO.job_id,
    result_run_id: completedDTO.planning_run_id,
    current_version_id: completedDTO.trip_version_id,
  })
  expect(completedRow?.started_at).not.toBeNull()
  expect(completedRow?.finished_at).not.toBeNull()
  expect(completedState.planner).toMatchObject({
    factory_calls: 1,
    planner_calls: 1,
    last_run_id: completedDTO.planning_run_id,
    gate_entered: true,
    gate_released: true,
    planner_mode: 'local_fake',
  })
  expect(completedState.integrity_check).toBe('ok')
  expect(completedState.foreign_key_violations).toEqual([])
  expect(completedState.isolation_audit).toEqual({ formal_file_attempts: 0, external_connect_attempts: 0 })

  const pageResultBodies = await Promise.all(browser.resultResponses)
  const pageOriginalResult = pageResultBodies.find(result => result.trip_id === completedDTO.trip_id)
  expect(pageOriginalResult?.planning.trip_version_id).toBe(completedDTO.trip_version_id)
  expect(pageOriginalResult?.data.days.map(day => day.attractions.map(attraction => attraction.name))).toEqual([
    ['M6隔离Fake景点1'],
    ['M6隔离Fake景点2'],
  ])

  const completedMarkerRaw = await recoveredPage.evaluate(storageKey => window.localStorage.getItem(storageKey), PENDING_STORAGE_KEY)
  expect(completedMarkerRaw).not.toBeNull()
  expect(completedMarkerRaw).not.toContain(FREE_TEXT_SENTINEL)

  for (const width of [390, 1280]) {
    await recoveredPage.setViewportSize({ width, height: width === 1280 ? 900 : 844 })
    await expect(recoveredPage.getByTestId('planning-state')).toBeVisible()
    await expect(continueLink).toBeVisible()
    await recoveredPage.screenshot({
      path: testInfo.outputPath(`home-complete-${width}.png`),
      fullPage: true,
    })
  }

  // A legal QA-created child advances the trip's current version without
  // changing this request's immutable result binding.
  const advanceResponse = await context.request.post(
    `${QA_ORIGIN}/api/__qa/trips/${encodeURIComponent(completedDTO.request_id)}/advance-current`,
    { headers: { Origin: QA_ORIGIN }, timeout: 10_000 },
  )
  expect(advanceResponse.status()).toBe(200)
  const advanced = await advanceResponse.json() as {
    trip_id: string
    parent_version_id: string
    current_version_id: string
    current_version_no: number
    request_result_version_id: string
  }
  expect(advanced).toEqual({
    trip_id: completedDTO.trip_id,
    parent_version_id: completedDTO.trip_version_id,
    current_version_id: expect.stringMatching(UUID_PATTERN),
    current_version_no: 2,
    request_result_version_id: completedDTO.trip_version_id,
  })
  expect(advanced.current_version_id).not.toBe(completedDTO.trip_version_id)

  const resultAfterAdvance = await readTripPlanResponse(context, resultPath)
  expect(resultAfterAdvance.trip_id).toBe(completedDTO.trip_id)
  expect(resultAfterAdvance.planning.trip_version_id).toBe(completedDTO.trip_version_id)
  expect(resultAfterAdvance.data).toEqual(originalResult.data)
  expect(resultAfterAdvance.data.overall_suggestions).toBe(FAKE_SUGGESTIONS)

  const currentResponse = await readTripPlanResponse(
    context,
    `/api/trips/${encodeURIComponent(completedDTO.trip_id)}`,
    false,
  )
  expect(currentResponse.trip_id).toBe(completedDTO.trip_id)
  expect(currentResponse.data.overall_suggestions).toBe(ADVANCED_SUGGESTIONS)
  const versionsResponse = await context.request.get(
    `${QA_ORIGIN}/api/trips/${encodeURIComponent(completedDTO.trip_id)}/versions`,
    { timeout: 10_000 },
  )
  expect(versionsResponse.status()).toBe(200)
  const versions = await versionsResponse.json() as Array<{
    trip_version_id: string
    version_no: number
    is_current: boolean
  }>
  const currentVersion = versions.find(version => version.is_current)
  expect(currentVersion).toMatchObject({
    trip_version_id: advanced.current_version_id,
    version_no: 2,
    is_current: true,
  })

  const requestAfterAdvanceResponse = await context.request.get(
    `${QA_ORIGIN}/api/trip/plan-requests/${encodeURIComponent(completedDTO.request_id)}`,
    { timeout: 10_000 },
  )
  expect(requestAfterAdvanceResponse.status()).toBe(200)
  const requestAfterAdvance = await requestAfterAdvanceResponse.json() as PlanningRequestDTO
  expect(requestAfterAdvance.trip_version_id).toBe(completedDTO.trip_version_id)
  expect(requestAfterAdvance.version_no).toBe(1)
  const finalState = await readQaState(context)
  expect(finalState.counts).toEqual({
    planning_requests: 1,
    trip_plan_jobs: 1,
    trips: 1,
    trip_versions: 2,
    planning_runs: 1,
  })
  expect(finalState.requests.find(item => item.request_id === completedDTO.request_id)).toMatchObject({
    request_id: completedDTO.request_id,
    job_id: completedDTO.job_id,
    planning_run_id: completedDTO.planning_run_id,
    status: 'succeeded',
    trip_id: completedDTO.trip_id,
    trip_version_id: completedDTO.trip_version_id,
    private_input_cleared: true,
    run_status: 'success',
    run_trip_id: completedDTO.trip_id,
    run_trip_version_id: completedDTO.trip_version_id,
    bound_version_no: 1,
    result_created_by_job_id: completedDTO.job_id,
    result_run_id: completedDTO.planning_run_id,
    current_version_id: advanced.current_version_id,
  })
  expect(finalState.planner).toMatchObject({
    factory_calls: 1,
    planner_calls: 1,
    last_run_id: completedDTO.planning_run_id,
    gate_entered: true,
    gate_released: true,
    planner_mode: 'local_fake',
  })
  expect(finalState.isolation_audit).toEqual({ formal_file_attempts: 0, external_connect_attempts: 0 })
  expect(finalState.integrity_check).toBe('ok')
  expect(finalState.foreign_key_violations).toEqual([])
  const finalStatePath = testInfo.outputPath('m6-real-final-qa-state.json')
  await writeFile(finalStatePath, JSON.stringify(finalState, null, 2), 'utf8')
  await testInfo.attach('m6-real-final-qa-state.json', {
    path: finalStatePath,
    contentType: 'application/json',
  })

  // Preserve the result's original source/link, prove there is no automatic
  // navigation, then click the real Home link into the now-current trip.
  await recoveredPage.waitForTimeout(700)
  expect(await recoveredPage.url()).toBe(`${QA_ORIGIN}/`)
  expect(await continueLink.getAttribute('href')).toBe(`/trips/${completedDTO.trip_id}`)
  expect(browserPlanPosts).toHaveLength(1)
  expect(browser.calls.filter(call => call.method === 'POST'
    && call.pathname === '/api/trip/plan-requests')).toHaveLength(1)
  expect(browser.resultResponses.length).toBeGreaterThanOrEqual(1)
  expect(browser.calls.some(call => call.method === 'GET'
    && call.pathname === `/api/trips/${completedDTO.trip_id}`)).toBe(false)

  await continueLink.click()
  await expect(recoveredPage).toHaveURL(`${QA_ORIGIN}/trips/${completedDTO.trip_id}`)
  await expect(recoveredPage.getByText(ADVANCED_SUGGESTIONS, { exact: true })).toBeVisible()
  expect(browser.calls.some(call => call.method === 'GET'
    && call.pathname === `/api/trips/${completedDTO.trip_id}`)).toBe(true)
  expect(browserPlanPosts).toHaveLength(1)
  expect(browserPageErrors).toEqual([])
  expect(blockedExternalOrigins.every(origin => origin !== new URL(QA_ORIGIN).origin)).toBe(true)
  expect(browser.calls.every(call => call.pathname === '/health' || call.pathname.startsWith('/api/'))).toBe(true)
})

test.afterEach(async ({ context }, testInfo) => {
  try {
    let cookie = (await context.cookies(QA_ORIGIN)).find(item => item.name === 'trip_session')
    if (!cookie) {
      const login = await context.request.post(`${QA_ORIGIN}/api/auth/login`, {
        headers: { Origin: QA_ORIGIN },
        data: { password: QA_PASSWORD },
        timeout: 5_000,
      })
      if (login.status() !== 200) return
      cookie = (await context.cookies(QA_ORIGIN)).find(item => item.name === 'trip_session')
    }
    if (!cookie) return

    // Ensure a failed assertion cannot leave the Fake Planner blocked, then
    // stop only this fixture through its session-protected QA endpoint.
    await context.request.post(`${QA_ORIGIN}/api/__qa/planner/release`, {
      headers: { Origin: QA_ORIGIN },
      timeout: 5_000,
    })
    const stopped = await context.request.post(`${QA_ORIGIN}/api/__qa/stop`, {
      headers: { Origin: QA_ORIGIN },
      timeout: 5_000,
    })
    if (testInfo.status === 'passed') expect(stopped.status()).toBe(200)
  } catch {
    if (testInfo.status === 'passed') throw new Error('M6 real fixture stop endpoint was not reachable after the test')
  }
})
