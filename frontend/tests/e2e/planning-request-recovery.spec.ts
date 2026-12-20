import { expect, test } from '@playwright/test'

const requestBody = {
  city: '杭州',
  start_date: '2026-11-01',
  end_date: '2026-11-01',
  travel_days: 1,
  transportation: '公共交通',
  accommodation: '经济型酒店',
  preferences: ['历史文化', '美食'],
  free_text_input: 'browser e2e private request text',
}

function requestDTO() {
  return {
    schema_version: 1,
    request_id: 'browser-request-1',
    job_id: 'browser-job-1',
    status: 'queued',
    server_id: 'browser-server-1',
    request_hash: 'b'.repeat(64),
    request_summary: {
      city: '杭州',
      start_date: '2026-11-01',
      end_date: '2026-11-01',
      travel_days: 1,
      transportation: '公共交通',
      accommodation: '经济型酒店',
      preferences: ['历史文化', '美食'],
    },
    planning_run_id: null,
    trip_id: null,
    trip_version_id: null,
    version_no: null,
    result_available: false,
    error_code: null,
    created_at: '2026-10-24T00:00:00Z',
    updated_at: '2026-10-24T00:00:00Z',
    started_at: null,
    finished_at: null,
  }
}

test('lost async POST response is found after an actual page reload without a second POST', async ({ page }) => {
  const server = { acceptedRequest: null as ReturnType<typeof requestDTO> | null }
  let postCount = 0
  let byKeyCount = 0
  let legacyCount = 0
  let healthCount = 0

  await page.route('**/*', route => {
    const target = new URL(route.request().url())
    const localQaOrigin = target.hostname === '127.0.0.1'
      && target.port === '5192'
      && (target.protocol === 'http:' || target.protocol === 'ws:')
    return localQaOrigin ? route.continue() : route.abort('blockedbyclient')
  })
  await page.route('**/api/auth/session', route => route.fulfill({ status: 401, body: '{}' }))
  await page.route('**/health', route => {
    healthCount += 1
    return route.fulfill({
      status: 200,
      contentType: 'application/json',
      body: JSON.stringify({ status: 'ok', service: 'trip-planner', version: 'e2e', capabilities: { trip_plan_async: true } }),
    })
  })
  await page.route('**/api/trip/plan', route => {
    legacyCount += 1
    return route.fulfill({ status: 500, body: 'legacy route must not be used' })
  })
  await page.route('**/api/trip/plan-requests**', async route => {
    const request = route.request()
    const url = new URL(request.url())
    if (request.method() === 'POST' && url.pathname === '/api/trip/plan-requests') {
      postCount += 1
      expect(request.headers()['idempotency-key']).toBe('browser-planning-key')
      expect(request.postDataJSON().free_text_input).toBe(requestBody.free_text_input)
      server.acceptedRequest = requestDTO()
      // The simulated server accepted the request, but the browser never received its reply.
      await route.abort('failed')
      return
    }
    if (request.method() === 'GET' && url.pathname === '/api/trip/plan-requests/by-key') {
      byKeyCount += 1
      expect(request.headers()['idempotency-key']).toBe('browser-planning-key')
      if (server.acceptedRequest) {
        await route.fulfill({ status: 200, contentType: 'application/json', body: JSON.stringify(server.acceptedRequest) })
      } else {
        await route.fulfill({ status: 404, contentType: 'application/json', body: JSON.stringify({ detail: { error_code: 'not_found', message: '未找到' } }) })
      }
      return
    }
    await route.abort('failed')
  })

  await page.goto('/')
  const firstPage = await page.evaluate(async body => {
    const recoveryPath = '/src/services/planning-request-recovery.ts'
    const apiPath = '/src/services/api.ts'
    const recovery = await import(recoveryPath)
    const api = await import(apiPath)
    const service = new recovery.PlanningRequestRecoveryService({
      storage: window.localStorage,
      createKey: () => 'browser-planning-key',
      api: {
        healthCheck: api.healthCheck,
        createPlanningRequest: api.createPlanningRequest,
        getPlanningRequestByKey: api.getPlanningRequestByKey,
        getPlanningRequest: api.getPlanningRequest,
        listRecentPlanningRequests: api.listRecentPlanningRequests,
        getPlanningRequestResult: api.getPlanningRequestResult,
        generateTripPlan: api.generateTripPlan,
      },
    })
    try {
      await service.start(body)
      return { code: 'unexpected_success' }
    } catch (error) {
      return {
        code: error instanceof Error && 'code' in error ? String(error.code) : 'unknown',
        marker: window.localStorage.getItem('trip-planner:planning-request-pending:v1'),
      }
    }
  }, requestBody)
  expect(firstPage.code).toBe('outcome_unknown')
  expect(firstPage.marker).toContain('browser-planning-key')
  expect(firstPage.marker).not.toContain('browser e2e private request text')
  expect(postCount).toBe(1)
  expect(legacyCount).toBe(0)

  await page.reload()
  const refreshedPage = await page.evaluate(async () => {
    const recoveryPath = '/src/services/planning-request-recovery.ts'
    const apiPath = '/src/services/api.ts'
    const recovery = await import(recoveryPath)
    const api = await import(apiPath)
    const service = new recovery.PlanningRequestRecoveryService({
      storage: window.localStorage,
      api: {
        healthCheck: api.healthCheck,
        createPlanningRequest: api.createPlanningRequest,
        getPlanningRequestByKey: api.getPlanningRequestByKey,
        getPlanningRequest: api.getPlanningRequest,
        listRecentPlanningRequests: api.listRecentPlanningRequests,
        getPlanningRequestResult: api.getPlanningRequestResult,
        generateTripPlan: api.generateTripPlan,
      },
    })
    const result = await service.recoverPending()
    return {
      kind: result.kind,
      requestId: result.kind === 'request' ? result.request.request_id : null,
    }
  })

  expect(refreshedPage.kind).toBe('request')
  expect(refreshedPage.requestId).toBe('browser-request-1')
  expect(byKeyCount).toBe(1)
  expect(postCount).toBe(1)
  expect(legacyCount).toBe(0)
  expect(healthCount, 'refresh queries the existing key and does not re-probe or create').toBe(1)
})

test('unmocked QA API and health probes return the local 503 guard', async ({ request }) => {
  for (const path of ['/api/m6-unmocked-probe', '/health']) {
    const response = await request.get(path)
    expect(new URL(response.url()).origin).toBe('http://127.0.0.1:5192')
    expect(response.status()).toBe(503)
    expect(await response.json()).toEqual({
      detail: { error_code: 'qa_request_blocked', message: '未模拟的QA请求已阻断' },
    })
  }
})
