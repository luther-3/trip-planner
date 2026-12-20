import { expect, test, type Page, type Route } from '@playwright/test'
import type {
  HotelThinFlow,
  HotelThinFlowArea,
  HotelThinFlowName,
  HotelThinFlowShortlist,
} from '@/types/hotels'

const sessionId = 'thin-session'
const tripId = 'thin-trip'
const digestBeforeEdit = 'names-digest-before-edit'
const digestAfterEdit = 'names-digest-after-edit'
const shortlistId = 'shortlist-thin'
const shortlistDigest = 'shortlist-digest'
const finalToken = 'selection-token-1'

const skeleton = {
  city: '重庆',
  start_date: '2026-09-01',
  end_date: '2026-09-03',
  day_count: 3,
  attraction_count: 1,
  must_attractions: [{
    name: '重庆中国三峡博物馆',
    address: '重庆市渝中区人民路236号',
    poi_id: 'poi-museum',
    location: { longitude: 106.55, latitude: 29.56 },
    day_index: 0,
  }],
  optional_attractions: [],
  compatibility_mode: true,
}

const area: HotelThinFlowArea = {
  id: 'area-central',
  strategy_kind: 'central_convenience',
  title: '中心便利',
  name: '解放碑附近',
  search_text: '解放碑',
  selection_status: 'proposed',
  center: { longitude: 106.58, latitude: 29.56 },
  radius_meters: 1500,
  metrics: {
    total_transit_seconds: 1800,
    worst_leg_seconds: 900,
    transfer_count: 1,
    benefit_attractions: ['重庆中国三峡博物馆'],
  },
  explanation: '到已锁定景点的公共交通更方便。',
}

const name = (value: string, position = 0): HotelThinFlowName => ({
  id: `name-${position + 1}`,
  logical_key: `hotel:${position + 1}`,
  name: value,
  position,
  card_order: position,
  visible_start_price_minor: 68000,
  distance_text: '步行约 8 分钟',
  opening_signal_text: null,
  status: 'usable',
})

const completedOcrProgress = {
  total: 1,
  completed: 1,
  failed: 0,
  pending: 0,
  active: 0,
  status: 'completed',
  job_id: 'ocr-job',
  job_status: 'succeeded',
  error_code: null,
} as const

const shortlist: HotelThinFlowShortlist = {
  id: shortlistId,
  strategy_kind: 'central_convenience',
  ranking_preference: 'balanced',
  digest: shortlistDigest,
  status: 'ready',
  candidates: [
    {
      selection_token: finalToken,
      position: 1,
      name: '重庆山城长名称酒店名名名名名名名名名名名名名名名名',
      metrics: {
        total_commute_seconds: 1800,
        worst_day_seconds: 900,
        transfer_count: 1,
        metro_walk_meters: 500,
        list_starting_price_minor: 68000,
        opening_year: 2022,
      },
      reasons: ['通勤时间较短'],
    },
  ],
}

function baseFlow(): HotelThinFlow {
  return {
    session_id: sessionId,
    trip_id: tripId,
    trip_version_id: 'trip-version-thin',
    is_current: true,
    stale: false,
    stage: 'ready',
    status: 'ready',
    skeleton,
    transportation: 'public_transit',
    recommended_areas: [area],
    selected_area: null,
    batch: null,
    enrichment_job: null,
    shortlist: null,
    names: [],
    name_confirmation: { confirmed: false, digest: null },
    current_names_digest: digestBeforeEdit,
    confirmed_digest: null,
    final_selection: null,
    finalization_job: null,
    pending: { enrichment: false, final_hotel: false, final_trip_version: false },
  }
}

function jsonRoute(route: Route, body: unknown, status = 200) {
  return route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })
}

async function installHappyPathMocks(page: Page) {
  let flow = baseFlow()
  let enrichmentReads = 0
  let finalizationReads = 0
  const writes: Array<{ method: string; url: string; body?: unknown }> = []

  await page.route('**/api/auth/session', route => jsonRoute(route, { authenticated: true }))
  await page.route(`**/api/hotel-flow/${sessionId}`, route => {
    if (route.request().method() !== 'GET') return route.continue()
    const current = structuredClone(flow)
    if (current.stage === 'enrichment_processing' && ++enrichmentReads >= 2) {
      flow = { ...flow, stage: 'shortlist_ready', status: 'completed', shortlist, enrichment_job: { id: 'enrichment-job', status: 'succeeded', error_code: null }, pending: { ...flow.pending, enrichment: false } }
    }
    if (current.stage === 'finalization_waiting' && ++finalizationReads >= 2) {
      flow = { ...flow, stage: 'completed', status: 'completed', final_selection: { status: 'completed', selection_token: finalToken, result_trip_version_id: 'result-version-thin', change_summary: '已写入最终酒店', hotel_return_explanation: '酒店位置已用于生成行程。' }, finalization_job: { id: 'final-job', status: 'succeeded', error_code: null }, pending: { ...flow.pending, final_hotel: false, final_trip_version: false } }
    }
    return jsonRoute(route, flow)
  })
  await page.route(`**/api/hotel-flow/${sessionId}/area-selection`, async route => {
    const body = route.request().postDataJSON() as Record<string, unknown>
    writes.push({ method: 'POST', url: route.request().url(), body })
    expect(body).toMatchObject({ area_id: area.id, expected_area_id: null })
    flow = { ...flow, selected_area: area }
    return jsonRoute(route, { session_id: sessionId, area_id: area.id, status: 'accepted', reused: false })
  })
  await page.route(`**/api/hotel-flow/${sessionId}/list-images`, async route => {
    const body = route.request().postData() ?? ''
    writes.push({ method: 'POST', url: route.request().url(), body })
    expect(route.request().headers()['content-type']).toMatch(/^multipart\/form-data; boundary=/)
    expect(body).toContain('name="files"')
    expect(body).toContain('name="source_platform"')
    expect(body).toContain('name="captured_at"')
    expect(body).toContain('name="ranking_preference"\r\n\r\nbalanced')
    expect(body).not.toMatch(/name="(?:area|query|filter|budget|adults|rooms|evidence|slice|issue|slot|digest)\b/i)
    flow = { ...flow, batch: { id: 'batch-thin', status: 'review_required', source_platform: 'ctrip', captured_at: '2026-08-01T12:00:00.000Z', failure_code: null, name_confirmation_hash: null, enrichment_digest: null, strategy_kind: area.strategy_kind, strategy_area_id: area.id, ranking_preference: 'balanced', processing_progress: completedOcrProgress }, names: [name('重庆山城酒店')], current_names_digest: digestBeforeEdit }
    return jsonRoute(route, { batch_id: 'batch-thin', status: 'received', reused: false }, 202)
  })
  await page.route(`**/api/hotel-flow/${sessionId}/names`, async route => {
    const body = route.request().postDataJSON() as Record<string, unknown>
    writes.push({ method: 'PATCH', url: route.request().url(), body })
    expect(body.expected_digest).toBe(digestBeforeEdit)
    expect(body.names).toEqual(['重庆山城长名称酒店'])
    flow = { ...flow, names: [name('重庆山城长名称酒店')], current_names_digest: digestAfterEdit }
    return jsonRoute(route, { session_id: sessionId, names: flow.names, digest: digestAfterEdit })
  })
  await page.route(`**/api/hotel-flow/${sessionId}/confirm-names`, async route => {
    const body = route.request().postDataJSON() as Record<string, unknown>
    writes.push({ method: 'POST', url: route.request().url(), body })
    expect(body.expected_digest).toBe(digestAfterEdit)
    flow = { ...flow, stage: 'enrichment_processing', status: 'running', confirmed_digest: digestAfterEdit, name_confirmation: { confirmed: true, digest: digestAfterEdit }, batch: { ...flow.batch!, status: 'processing', name_confirmation_hash: digestAfterEdit }, enrichment_job: { id: 'enrichment-job', status: 'queued', error_code: null }, pending: { ...flow.pending, enrichment: true } }
    enrichmentReads = 0
    return jsonRoute(route, { session_id: sessionId, batch_id: 'batch-thin', digest: digestAfterEdit, reused: false, stage: 'names_confirmed_waiting_enrichment' }, 202)
  })
  await page.route(`**/api/hotel-flow/${sessionId}/final-hotel`, async route => {
    const body = route.request().postDataJSON() as Record<string, unknown>
    writes.push({ method: 'POST', url: route.request().url(), body })
    expect(body).toMatchObject({ selection_token: finalToken, expected_shortlist_id: shortlistId, expected_digest: shortlistDigest })
    flow = { ...flow, stage: 'finalization_waiting', status: 'running', final_selection: { status: 'waiting', selection_token: finalToken, result_trip_version_id: null, change_summary: null, hotel_return_explanation: null }, finalization_job: { id: 'final-job', status: 'queued', error_code: null }, pending: { ...flow.pending, final_hotel: true, final_trip_version: true } }
    finalizationReads = 0
    return jsonRoute(route, { confirmation_id: 'confirmation-thin', job_id: 'final-job', stage: 'finalization_waiting', reused: false }, 202)
  })

  return { writes }
}

test('thin hotel happy path uses the compact API boundaries and completes', async ({ page }) => {
  const { writes } = await installHappyPathMocks(page)
  await page.setViewportSize({ width: 390, height: 900 })
  await page.goto(`/hotel-flow/${sessionId}`)
  await expect(page.getByRole('heading', { name: '为这次行程选一处住处' })).toBeVisible()
  await page.getByTestId(`hotel-thin-select-area-${area.id}`).click()
  await page.getByTestId('hotel-thin-upload-files').setInputFiles({ name: 'list.png', mimeType: 'image/png', buffer: Buffer.from('fixture') })
  await page.getByTestId('hotel-thin-upload-submit').click()
  await expect(page.getByTestId('hotel-thin-names-step')).toBeVisible()
  await page.getByTestId('hotel-thin-name-0').fill('重庆山城长名称酒店')
  await page.getByTestId('hotel-thin-save-names').click()
  await page.getByTestId('hotel-thin-confirm-names').click()
  await expect(page.getByTestId('hotel-thin-candidates-step')).toBeVisible({ timeout: 5_000 })
  await page.getByTestId('hotel-thin-choose-candidate-1').click()
  await page.getByTestId('hotel-thin-final-submit').click()
  await expect(page.getByTestId('hotel-thin-completed')).toBeVisible({ timeout: 5_000 })
  const resultLink = page.getByTestId('hotel-thin-view-result')
  await expect(resultLink).toBeVisible()
  await expect(resultLink).toHaveAttribute('href', `/trips/${tripId}`)
  await resultLink.click()
  await expect(page).toHaveURL(new RegExp(`/trips/${tripId}$`))
  expect(writes.map(write => write.method)).toEqual(['POST', 'POST', 'PATCH', 'POST', 'POST'])
})

test('thin upload fixes the independent low-price preference and restores it from the server', async ({ page }) => {
  const session = 'ranking-preference-session'
  const state = await installThinFlowGetter(page, session, {
    ...baseFlow(),
    session_id: session,
    recommended_areas: [{ ...area, strategy_kind: 'balanced', title: '均衡选择' }],
    selected_area: { ...area, strategy_kind: 'balanced', title: '均衡选择' },
  })
  let submittedRankingPreference = ''
  await page.route(`**/api/hotel-flow/${session}/list-images`, async route => {
    const body = route.request().postData() ?? ''
    expect(body).toContain('name="ranking_preference"\r\n\r\nvalue_potential')
    submittedRankingPreference = 'value_potential'
    state.flow = {
      ...state.flow,
      stage: 'shortlist_ready',
      status: 'completed',
      batch: {
        id: 'batch-ranking-pref', status: 'shortlist_ready', source_platform: 'ctrip',
        captured_at: '2026-08-01T12:00:00.000Z', failure_code: null,
        name_confirmation_hash: digestAfterEdit, enrichment_digest: digestAfterEdit,
        strategy_kind: 'balanced', strategy_area_id: 'area-central',
        ranking_preference: 'value_potential',
      },
      names: [name('低价酒店')],
      current_names_digest: digestAfterEdit,
      name_confirmation: { confirmed: true, digest: digestAfterEdit },
      shortlist: { ...shortlistWithCandidates(1), strategy_kind: 'balanced', ranking_preference: 'value_potential' },
    }
    return jsonRoute(route, { batch_id: 'batch-ranking-pref', status: 'received', reused: false }, 202)
  })

  await page.goto(`/hotel-flow/${session}`)
  await expect(page.getByTestId('hotel-thin-ranking-preference')).toHaveValue('balanced')
  await page.getByTestId('hotel-thin-ranking-preference').selectOption('value_potential')
  await page.getByTestId('hotel-thin-upload-files').setInputFiles({ name: 'list.png', mimeType: 'image/png', buffer: Buffer.from('fixture') })
  await page.getByTestId('hotel-thin-upload-submit').click()
  await expect(page.getByTestId('hotel-thin-ranking-snapshot')).toContainText('酒店排序：低价优先（上传后已固定）')
  await expect(page.getByTestId('hotel-thin-shortlist-ranking')).toContainText('酒店排序：低价优先')
  expect(submittedRankingPreference).toBe('value_potential')
  await page.getByTestId('hotel-thin-refresh').click()
  await expect(page.getByTestId('hotel-thin-ranking-snapshot')).toContainText('酒店排序：低价优先（上传后已固定）')
  await expect(page.getByTestId('hotel-thin-ranking-preference')).toHaveCount(0)
})

const longHotelName = '重庆山城长名称酒店名名名名名名名名名名名名名名名名名名名名名名'

const resultTrip = {
  city: '重庆',
  start_date: '2026-09-01',
  end_date: '2026-09-03',
  days: [],
  weather_info: [],
  overall_suggestions: '按已锁定景点安排行程。',
}

const candidate = (position: number) => ({
  selection_token: `selection-token-${position}`,
  position,
  name: position === 1 ? longHotelName : `重庆候选酒店 ${position}`,
  metrics: {
    total_commute_seconds: 1500 + position * 60,
    worst_day_seconds: 700 + position * 30,
    transfer_count: position % 2,
    metro_walk_meters: 400 + position * 30,
    list_starting_price_minor: 62000 + position * 1000,
    opening_year: position === 5 ? null : 2020 + position,
  },
  reasons: ['通勤时间较短'],
})

const extraAreas: HotelThinFlowArea[] = [
  area,
  { ...area, id: 'area-balanced', strategy_kind: 'balanced', title: '均衡选择', name: '观音桥附近', search_text: '观音桥' },
  { ...area, id: 'area-value', strategy_kind: 'value_potential', title: '价格潜力', name: '沙坪坝附近', search_text: '沙坪坝' },
]

function shortlistWithCandidates(count = 5): HotelThinFlowShortlist {
  return {
    id: shortlistId,
    digest: shortlistDigest,
    status: 'ready',
    candidates: Array.from({ length: count }, (_, index) => candidate(index + 1)),
  }
}

function readyFlow(session = sessionId, count = 5): HotelThinFlow {
  return {
    ...baseFlow(),
    session_id: session,
    trip_id: `trip-${session}`,
    stage: 'shortlist_ready',
    status: 'completed',
    recommended_areas: extraAreas,
    selected_area: area,
    batch: {
      id: 'batch-thin',
      status: 'shortlist_ready',
      source_platform: 'ctrip',
      captured_at: '2026-08-01T12:00:00.000Z',
      failure_code: null,
      name_confirmation_hash: digestAfterEdit,
      enrichment_digest: digestAfterEdit,
    },
    names: [name(longHotelName)],
    current_names_digest: digestAfterEdit,
    confirmed_digest: digestAfterEdit,
    name_confirmation: { confirmed: true, digest: digestAfterEdit },
    shortlist: shortlistWithCandidates(count),
  }
}

async function installThinFlowGetter(
  page: Page,
  session: string,
  initial: HotelThinFlow,
  onRead?: (state: { flow: HotelThinFlow; reads: number }) => void,
) {
  await page.route('**/api/auth/session', route => jsonRoute(route, { authenticated: true }))
  const state = { flow: initial, reads: 0 }
  await page.route(`**/api/hotel-flow/${session}`, route => {
    if (route.request().method() !== 'GET') return route.continue()
    state.reads += 1
    onRead?.(state)
    return jsonRoute(route, state.flow)
  })
  return state
}

async function installResultMocks(page: Page, session = 'result-thin') {
  await page.route('**/api/auth/session', route => jsonRoute(route, { authenticated: true }))
  await page.route('**/api/trips/trip-result', route => jsonRoute(route, { data: resultTrip }))
  await page.route('**/api/trips/trip-result/restaurants/current', route => jsonRoute(route, { detail: '没有已保存的餐厅建议' }, 404))
  await page.route(`**/api/hotel-flow/${session}`, route => jsonRoute(route, { ...baseFlow(), session_id: session }))
}

test('result waits for a delayed healthy flag before opening the thin flow', async ({ page }) => {
  await installResultMocks(page)
  let healthCalls = 0
  let healthSettled = false
  let createCalls = 0
  await page.route('**/health', async route => {
    healthCalls += 1
    await new Promise(resolve => setTimeout(resolve, 300))
    healthSettled = true
    return jsonRoute(route, { status: 'healthy', capabilities: { hotel_thin_flow_enabled: true } })
  })
  await page.route('**/api/trips/trip-result/hotel-flow', async route => {
    createCalls += 1
    expect(route.request().method()).toBe('POST')
    expect(route.request().postDataJSON()).toEqual({})
    return jsonRoute(route, {
      session_id: 'result-thin', trip_id: 'trip-result', trip_version_id: 'version-result', status: 'ready', reused: false,
    }, 201)
  })

  await page.goto('/trips/trip-result')
  const hotelEntry = page.getByTestId('hotel-entry')
  await expect(hotelEntry).toBeVisible()
  await hotelEntry.click()
  await expect(page).toHaveURL(/\/hotel-flow\/result-thin$/)
  expect(healthCalls).toBe(1)
  expect(healthSettled).toBe(true)
  expect(createCalls).toBe(1)
  await expect(page.getByRole('heading', { name: '为这次行程选一处住处' })).toBeVisible()
})

test('result keeps the legacy hotel route when the thin flag is false', async ({ page }) => {
  await installResultMocks(page)
  let createCalls = 0
  await page.route('**/health', route => jsonRoute(route, { status: 'healthy', capabilities: { hotel_thin_flow_enabled: false } }))
  await page.route('**/api/trips/trip-result/hotel-flow', route => { createCalls += 1; return jsonRoute(route, {}) })

  await page.goto('/trips/trip-result')
  await page.getByTestId('hotel-entry').click()
  await expect(page).toHaveURL(/\/trips\/trip-result\/hotels$/)
  expect(createCalls).toBe(0)
})

test('result keeps the legacy hotel route when the capability health call fails', async ({ page }) => {
  await installResultMocks(page)
  let createCalls = 0
  await page.route('**/health', route => jsonRoute(route, { detail: 'health unavailable' }, 503))
  await page.route('**/api/trips/trip-result/hotel-flow', route => { createCalls += 1; return jsonRoute(route, {}) })

  await page.goto('/trips/trip-result')
  await page.getByTestId('hotel-entry').click()
  await expect(page).toHaveURL(/\/trips\/trip-result\/hotels$/)
  expect(createCalls).toBe(0)
})

const resultCapabilityEntries = ['audit-entry', 'readiness-entry', 'restaurant-entry', 'ticket-entry']

test('result enables only entries advertised by health capabilities', async ({ page }) => {
  await installResultMocks(page)
  await page.route('**/health', route => jsonRoute(route, {
    status: 'healthy',
    capabilities: {
      audit_enabled: true,
      restaurant_enabled: true,
      ticket_enabled: true,
      readiness_enabled: true,
      hotel_thin_flow_enabled: true,
    },
  }))

  await page.goto('/trips/trip-result')
  for (const testId of resultCapabilityEntries) await expect(page.getByTestId(testId)).toBeEnabled()
  await expect(page.getByTestId('hotel-entry')).toBeEnabled()
})

test('result disables capability entries when the feature flags are off', async ({ page }) => {
  await installResultMocks(page)
  await page.route('**/health', route => jsonRoute(route, {
    status: 'healthy',
    capabilities: {
      audit_enabled: false,
      restaurant_enabled: false,
      ticket_enabled: false,
      readiness_enabled: false,
      hotel_thin_flow_enabled: false,
    },
  }))

  await page.goto('/trips/trip-result')
  for (const testId of resultCapabilityEntries) await expect(page.getByTestId(testId)).toBeDisabled()
  // Hotel keeps the existing legacy fallback when its thin-flow flag is off.
  await expect(page.getByTestId('hotel-entry')).toBeEnabled()
})

test('result conservatively disables non-legacy entries when health is unavailable', async ({ page }) => {
  await installResultMocks(page)
  await page.route('**/health', route => jsonRoute(route, { detail: 'health unavailable' }, 503))

  await page.goto('/trips/trip-result')
  for (const testId of resultCapabilityEntries) {
    await expect(page.getByTestId(testId)).toBeDisabled()
    await expect(page.getByTestId(testId)).toHaveAttribute('title', '功能状态暂时不可用，请稍后再试')
  }
  await expect(page.getByTestId('hotel-entry')).toBeEnabled()
})

for (const width of [360, 390, 768]) {
  test(`result capability controls do not overflow at ${width}px`, async ({ page }) => {
    await installResultMocks(page)
    await page.route('**/health', route => jsonRoute(route, {
      status: 'healthy',
      capabilities: {
        audit_enabled: true,
        restaurant_enabled: true,
        ticket_enabled: true,
        readiness_enabled: true,
        hotel_thin_flow_enabled: false,
      },
    }))
    await page.setViewportSize({ width, height: 900 })
    await page.goto('/trips/trip-result')
    await expect(page.getByTestId('audit-entry')).toBeEnabled()
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true)
  })
}

test('thin flow polls active enrichment, stops when ready, and does not poll a ready flow', async ({ page }) => {
  const session = 'poll-session'
  const active = {
    ...readyFlow(session, 0),
    stage: 'enrichment_processing' as const,
    status: 'running' as const,
    shortlist: null,
    enrichment_job: { id: 'enrichment-job', status: 'queued', error_code: null },
    batch: { ...readyFlow(session, 0).batch!, status: 'processing' as const },
    pending: { enrichment: true, final_hotel: false, final_trip_version: false },
  }
  let state!: { flow: HotelThinFlow; reads: number }
  state = await installThinFlowGetter(page, session, active, current => {
    if (current.reads >= 2) current.flow = readyFlow(session)
  })
  await page.goto(`/hotel-flow/${session}`)
  await expect(page.getByTestId('hotel-thin-candidates-step')).toBeVisible({ timeout: 6_000 })
  expect(state.reads).toBeGreaterThanOrEqual(2)

  const readyState = await installThinFlowGetter(page, 'ready-session', readyFlow('ready-session'))
  await page.goto('/hotel-flow/ready-session')
  await expect(page.getByTestId('hotel-thin-candidates-step')).toBeVisible()
  await page.waitForTimeout(2_200)
  expect(readyState.reads).toBe(1)
})

test('thin flow shows area discovery progress instead of an empty state', async ({ page }) => {
  const session = 'area-discovery-session'
  const initial: HotelThinFlow = {
    ...baseFlow(session),
    stage: 'discovering',
    status: 'discovering',
    recommended_areas: [],
  }
  const state = await installThinFlowGetter(page, session, initial, current => {
    if (current.reads >= 2) {
      current.flow = { ...readyFlow(session), recommended_areas: [area], selected_area: null }
    }
  })

  await page.goto(`/hotel-flow/${session}`)
  await expect(page.getByTestId('hotel-thin-area-discovering')).toBeVisible()
  await expect(page.getByTestId('hotel-thin-area-empty')).toHaveCount(0)
  await expect(page.getByTestId(`hotel-thin-area-card-${area.id}`)).toBeVisible({ timeout: 6_000 })
  expect(state.reads).toBeGreaterThanOrEqual(2)
})

test('hotel names stay locked until screenshot recognition is complete', async ({ page }) => {
  const session = 'ocr-progress-session'
  const initial: HotelThinFlow = {
    ...baseFlow(session),
    stage: 'name_review',
    status: 'running',
    recommended_areas: [area],
    selected_area: area,
    batch: {
      id: 'ocr-progress-batch',
      status: 'processing',
      source_platform: 'ctrip',
      captured_at: '2026-09-18T08:40:54.388Z',
      failure_code: null,
      name_confirmation_hash: null,
      enrichment_digest: null,
      processing_progress: {
        ...completedOcrProgress,
        completed: 1,
        total: 3,
        pending: 2,
        active: 1,
        status: 'started',
        job_status: 'leased',
      },
    },
  }
  const state = await installThinFlowGetter(page, session, initial, current => {
    if (current.reads >= 2) {
      current.flow = {
        ...current.flow,
        status: 'ready',
        batch: {
          ...current.flow.batch!,
          status: 'review_required',
          processing_progress: {
            ...completedOcrProgress,
            completed: 3,
            total: 3,
          },
        },
        names: [name('重庆江畔酒店')],
      }
    }
  })

  await page.goto(`/hotel-flow/${session}`)
  await expect(page.getByTestId('hotel-thin-ocr-progress')).toContainText('已完成 1 / 3 项')
  await expect(page.getByTestId('hotel-thin-name-0')).toHaveCount(0)
  await expect(page.getByTestId('hotel-thin-add-name')).toHaveCount(0)
  await expect(page.getByTestId('hotel-thin-confirm-names')).toHaveCount(0)

  await expect(page.getByTestId('hotel-thin-name-0')).toHaveValue('重庆江畔酒店', { timeout: 6_000 })
  await expect(page.getByTestId('hotel-thin-confirm-names')).toBeVisible()
  expect(state.reads).toBeGreaterThanOrEqual(2)
})

test('completed screenshot recognition with no names still allows a manual hotel name', async ({ page }) => {
  const session = 'ocr-empty-manual-session'
  const digest = 'manual-name-digest'
  const completedWithoutNames: HotelThinFlow = {
    ...baseFlow(session),
    stage: 'name_review',
    status: 'ready',
    recommended_areas: [area],
    selected_area: area,
    batch: {
      id: 'ocr-empty-batch',
      status: 'review_required',
      source_platform: 'ctrip',
      captured_at: '2026-09-18T08:40:54.388Z',
      failure_code: null,
      name_confirmation_hash: null,
      enrichment_digest: null,
      processing_progress: { ...completedOcrProgress, total: 2, completed: 2 },
    },
  }
  const state = await installThinFlowGetter(page, session, completedWithoutNames)
  await page.route(`**/api/hotel-flow/${session}/names`, async route => {
    expect(route.request().method()).toBe('PATCH')
    expect(route.request().postDataJSON()).toEqual({ names: ['重庆江畔酒店'], expected_digest: digestBeforeEdit })
    state.flow = {
      ...state.flow,
      names: [name('重庆江畔酒店')],
      current_names_digest: digest,
    }
    return jsonRoute(route, { session_id: session, names: state.flow.names, digest })
  })
  await page.route(`**/api/hotel-flow/${session}/confirm-names`, async route => {
    expect(route.request().postDataJSON()).toEqual({ expected_digest: digest })
    state.flow = {
      ...state.flow,
      status: 'running',
      stage: 'names_confirmed_waiting_enrichment',
      name_confirmation: { confirmed: true, digest },
      confirmed_digest: digest,
      enrichment_job: { id: 'enrichment-job', status: 'queued', error_code: null },
      pending: { enrichment: true, final_hotel: false, final_trip_version: false },
    }
    return jsonRoute(route, { session_id: session, batch_id: 'ocr-empty-batch', digest, reused: false }, 202)
  })

  await page.goto(`/hotel-flow/${session}`)
  await expect(page.getByTestId('hotel-thin-ocr-no-names')).toContainText('你可以手动添加')
  await expect(page.getByTestId('hotel-thin-add-name')).toBeVisible()
  const confirm = page.getByTestId('hotel-thin-confirm-names')
  await expect(confirm).toBeDisabled()
  await page.getByTestId('hotel-thin-add-name').click()
  await page.getByTestId('hotel-thin-name-0').fill('重庆江畔酒店')
  await expect(confirm).toBeDisabled()
  await page.getByTestId('hotel-thin-save-names').click()
  await expect(confirm).toBeEnabled()
  await confirm.click()
  await expect(page.getByText('名称已确认，正在准备候选酒店。')).toBeVisible()
})

test('terminal screenshot errors with pending items stay locked and do not offer an unsupported retry', async ({ page }) => {
  const session = 'ocr-terminal-error-session'
  const failed: HotelThinFlow = {
    ...baseFlow(session),
    stage: 'name_review',
    status: 'failed',
    recommended_areas: [area],
    selected_area: area,
    batch: {
      id: 'ocr-terminal-error-batch',
      status: 'processing',
      source_platform: 'ctrip',
      captured_at: '2026-09-18T08:40:54.388Z',
      failure_code: null,
      name_confirmation_hash: null,
      enrichment_digest: null,
      processing_progress: {
        ...completedOcrProgress,
        total: 3,
        completed: 1,
        pending: 2,
        active: 0,
        status: 'error',
        job_status: 'failed',
        error_code: 'ocr_worker_failed',
      },
    },
  }
  await installThinFlowGetter(page, session, failed)

  await page.goto(`/hotel-flow/${session}`)
  await expect(page.getByTestId('hotel-thin-ocr-failed')).toContainText('截图整理任务已停止')
  await expect(page.getByTestId('hotel-thin-ocr-progress')).toHaveCount(0)
  await expect(page.getByTestId('hotel-thin-add-name')).toHaveCount(0)
  await expect(page.getByTestId('hotel-thin-confirm-names')).toHaveCount(0)
  await expect(page.getByTestId('hotel-thin-retry-saved-images')).toHaveCount(0)
})

test('successful but incomplete screenshot jobs do not spin or unlock names', async ({ page }) => {
  const session = 'ocr-incomplete-session'
  const incomplete: HotelThinFlow = {
    ...baseFlow(session),
    stage: 'name_review',
    status: 'failed',
    batch: {
      id: 'ocr-incomplete-batch',
      status: 'processing',
      source_platform: 'ctrip',
      captured_at: '2026-09-18T08:40:54.388Z',
      failure_code: null,
      name_confirmation_hash: null,
      enrichment_digest: null,
      processing_progress: {
        ...completedOcrProgress,
        total: 3,
        completed: 1,
        pending: 2,
        active: 0,
        status: 'incomplete',
        job_status: 'succeeded',
      },
    },
  }
  await installThinFlowGetter(page, session, incomplete)

  await page.goto(`/hotel-flow/${session}`)
  await expect(page.getByTestId('hotel-thin-ocr-failed')).toContainText('仍有截图内容未处理')
  await expect(page.getByTestId('hotel-thin-ocr-progress')).toHaveCount(0)
  await expect(page.getByTestId('hotel-thin-add-name')).toHaveCount(0)
  await expect(page.getByTestId('hotel-thin-confirm-names')).toHaveCount(0)
})

test('thin flow retries OCR from the saved original instead of merely refreshing', async ({ page }) => {
  const session = 'ocr-retry-session'
  const initial: HotelThinFlow = {
    ...baseFlow(),
    session_id: session,
    trip_id: `trip-${session}`,
    stage: 'name_review',
    status: 'ready',
    recommended_areas: [area],
    selected_area: area,
    batch: {
      id: 'failed-ocr-batch',
      status: 'partial',
      source_platform: 'meituan',
      captured_at: '2026-09-18T08:40:54.388Z',
      failure_code: null,
      name_confirmation_hash: null,
      enrichment_digest: null,
      processing_progress: {
        ...completedOcrProgress,
        total: 1,
        completed: 0,
        failed: 1,
        status: 'partial',
      },
    },
  }
  const state = await installThinFlowGetter(page, session, initial)
  let retryCalls = 0
  await page.route('**/api/hotel-list-batches/failed-ocr-batch/retry', route => {
    retryCalls += 1
    expect(route.request().method()).toBe('POST')
    expect(route.request().headers()['idempotency-key']).toMatch(/^hotel-list-retry-/)
    state.flow = {
      ...state.flow,
      batch: {
        ...state.flow.batch!,
        status: 'processing',
        processing_progress: {
          ...completedOcrProgress,
          completed: 0,
          total: 1,
          pending: 1,
          status: 'pending',
          job_status: 'queued',
        },
      },
    }
    return jsonRoute(route, { status: 'processing', job_id: 'ocr-retry-job', reused: false }, 202)
  })

  await page.goto(`/hotel-flow/${session}`)
  await expect(page.getByTestId('hotel-thin-ocr-retry-message')).toContainText('原图已经保存')
  await expect(page.getByTestId('hotel-thin-add-name')).toBeVisible()
  await page.getByTestId('hotel-thin-retry-saved-images').click()
  await expect.poll(() => retryCalls).toBe(1)
  await expect(page.getByTestId('hotel-thin-retry-saved-images')).toHaveCount(0)
})

test('thin flow shows the stage funnel when fewer than three candidates survive', async ({ page }) => {
  const session = 'shortage-funnel-session'
  const flow = {
    ...readyFlow(session, 2),
    shortlist: {
      ...shortlistWithCandidates(2),
      funnel: {
        confirmed_names: 24,
        resolve_input: 24,
        resolve_attempted: 24,
        resolve_succeeded: 20,
        resolve_failed: 4,
        resolve_ambiguous: 0,
        unique_properties: 20,
        prescreen_input: 20,
        prescreen_attempted: 20,
        prescreen_succeeded: 5,
        route_rejected: 3,
        metro_gate_rejected: 0,
        eligible: 2,
        selected: 2,
        budget_limited: false,
        reason_counts: { route_incomplete: 3, resolve_no_match: 4 },
        reasons: [{ code: 'route_incomplete', count: 3 }, { code: 'resolve_no_match', count: 4 }],
      },
    },
  }
  await installThinFlowGetter(page, session, flow)
  await page.goto(`/hotel-flow/${session}`)
  await expect(page.getByTestId('hotel-thin-shortlist-funnel')).toBeVisible()
  await expect(page.getByTestId('hotel-thin-shortlist-funnel')).toContainText('名称 24')
  await expect(page.getByTestId('hotel-thin-shortlist-funnel')).toContainText('route_incomplete：3')
})

test('thin flow exposes full-name retry for a legacy short shortlist without a funnel', async ({ page }) => {
  const session = 'legacy-shortlist-retry-session'
  const state = await installThinFlowGetter(page, session, readyFlow(session, 1))
  let retryCalls = 0
  await page.route(`**/api/hotel-flow/${session}/retry-enrichment`, async route => {
    retryCalls += 1
    expect(route.request().postDataJSON()).toEqual({ expected_digest: digestAfterEdit })
    state.flow = {
      ...state.flow,
      stage: 'enrichment_processing',
      status: 'running',
      shortlist: null,
      enrichment_job: { id: 'retry-job', status: 'queued', error_code: null },
      batch: { ...state.flow.batch!, status: 'processing' },
      pending: { ...state.flow.pending, enrichment: true },
    }
    return jsonRoute(route, { session_id: session, batch_id: 'batch-thin', digest: digestAfterEdit, job_id: 'retry-job', reused: false, stage: 'enrichment_processing' }, 200)
  })
  await page.goto(`/hotel-flow/${session}`)
  await expect(page.getByTestId('hotel-thin-retry-all-names')).toHaveText('重新核查全部名称')
  await page.getByTestId('hotel-thin-retry-enrichment').click()
  await expect.poll(() => retryCalls).toBe(1)
})

test('thin flow refresh resumes persisted finalization progress', async ({ page }) => {
  const session = 'refresh-session'
  const waiting = {
    ...readyFlow(session, 1),
    stage: 'finalization_waiting' as const,
    status: 'running' as const,
    final_selection: { status: 'waiting', selection_token: finalToken, result_trip_version_id: null, change_summary: null, hotel_return_explanation: null },
    finalization_job: { id: 'final-job', status: 'queued', error_code: null },
    pending: { enrichment: false, final_hotel: true, final_trip_version: true },
  }
  const completed = {
    ...waiting,
    stage: 'completed' as const,
    status: 'completed' as const,
    final_selection: { status: 'completed', selection_token: finalToken, result_trip_version_id: 'result-version', change_summary: '已写入最终酒店', hotel_return_explanation: '酒店位置已用于生成行程。' },
    finalization_job: { id: 'final-job', status: 'succeeded', error_code: null },
    pending: { enrichment: false, final_hotel: false, final_trip_version: false },
  }
  const state = await installThinFlowGetter(page, session, waiting, current => {
    if (current.reads >= 2) current.flow = completed
  })
  await page.goto(`/hotel-flow/${session}`)
  await expect(page.getByTestId('hotel-thin-final-waiting')).toBeVisible()
  await expect(page.getByTestId('hotel-thin-final-waiting')).toHaveAttribute('aria-live', 'polite')
  await page.reload()
  await expect(page.getByTestId('hotel-thin-completed')).toBeVisible()
  await expect(page.getByTestId('hotel-thin-completed')).toHaveAttribute('role', 'status')
  expect(state.reads).toBe(2)
})

test('completed hotel flow can recover only missing meals and polls projection', async ({ page }) => {
  const session = 'meal-recovery-session'
  const completed: HotelThinFlow = {
    ...readyFlow(session, 1),
    stage: 'completed',
    final_selection: {
      status: 'completed', selection_token: finalToken,
      result_trip_version_id: 'hotel-version', change_summary: '酒店已写入',
      hotel_return_explanation: '每天返回同一酒店',
    },
    finalization_job: { id: 'final-job', status: 'succeeded', error_code: null },
    meal_completion: { status: 'absent', run_id: null, result_trip_version_id: 'hotel-version' },
  }
  const state = await installThinFlowGetter(page, session, completed, current => {
    if (current.flow.meal_completion?.status === 'pending' && current.reads >= 3) {
      current.flow = {
        ...current.flow,
        meal_completion: { status: 'ready', run_id: 'meal-run', result_trip_version_id: 'meal-version' },
      }
    }
  })
  let retryCalls = 0
  await page.route(`**/api/hotel-flow/${session}/retry-meals`, route => {
    retryCalls += 1
    state.flow = {
      ...state.flow,
      meal_completion: { status: 'pending', run_id: 'meal-run', result_trip_version_id: null },
    }
    return jsonRoute(route, {
      status: 'processing', run_id: 'meal-run', job_id: 'meal-job',
      trip_version_id: 'hotel-version', reused: false,
    }, 202)
  })
  await page.goto(`/hotel-flow/${session}`)
  await expect(page.getByTestId('hotel-thin-meals-incomplete')).toBeVisible()
  await page.getByTestId('hotel-thin-retry-meals').click()
  await expect(page.getByTestId('hotel-thin-action-notice')).toContainText('餐食补齐任务已启动')
  await expect(page.getByTestId('hotel-thin-meals-pending')).toBeVisible()
  await expect(page.getByTestId('hotel-thin-meals-ready')).toBeVisible({ timeout: 6_000 })
  await expect(page.getByTestId('hotel-thin-action-notice')).toContainText('完整行程已更新')
  await expect.poll(() => retryCalls).toBe(1)
})

test('post-commit meal failure keeps the hotel result successful and retries meals only', async ({ page }) => {
  const session = 'postcommit-meal-failure-session'
  const failed = {
    ...readyFlow(session, 1),
    stage: 'completed' as const,
    status: 'completed' as const,
    final_selection: {
      status: 'succeeded', selection_token: finalToken,
      result_trip_version_id: 'committed-hotel-version',
      change_summary: '酒店行程已保存', hotel_return_explanation: '每天返回所选酒店',
    },
    finalization_job: { id: 'final-job', status: 'succeeded', error_code: null },
    meal_completion: {
      status: 'failed' as const, run_id: null,
      result_trip_version_id: 'committed-hotel-version', error_code: 'restaurant_ensure_failed',
    },
    pending: { enrichment: false, final_hotel: false, final_trip_version: false },
  }
  const state = await installThinFlowGetter(page, session, failed)
  let mealRetries = 0
  let finalizationRetries = 0
  await page.route(`**/api/hotel-flow/${session}/retry-meals`, async route => {
    mealRetries += 1
    state.flow = {
      ...state.flow,
      meal_completion: {
        status: 'pending', run_id: 'recovered-meal-run',
        result_trip_version_id: null,
      },
    }
    return jsonRoute(route, {
      status: 'processing', run_id: 'recovered-meal-run', job_id: 'recovered-meal-job',
      trip_version_id: 'committed-hotel-version', reused: false,
    }, 202)
  })
  await page.route(`**/api/hotel-flow/${session}/final-hotel`, async route => {
    finalizationRetries += 1
    return route.abort()
  })

  await page.goto(`/hotel-flow/${session}`)
  await expect(page.getByTestId('hotel-thin-completed')).toBeVisible()
  await expect(page.getByTestId('hotel-thin-final-failed')).toHaveCount(0)
  await expect(page.getByTestId('hotel-thin-meals-failed')).toBeVisible()
  await page.getByTestId('hotel-thin-retry-meals').click()
  await expect(page.getByTestId('hotel-thin-action-notice')).toContainText('餐食补齐任务已启动')
  await expect(page.getByTestId('hotel-thin-meals-pending')).toBeVisible()
  expect(mealRetries).toBe(1)
  expect(finalizationRetries).toBe(0)
})

test('disabled meal follow-up is visible without suggesting a retry can succeed', async ({ page }) => {
  const session = 'disabled-meal-followup-session'
  const disabled = {
    ...readyFlow(session, 1),
    stage: 'completed' as const,
    status: 'completed' as const,
    final_selection: {
      status: 'succeeded', selection_token: finalToken,
      result_trip_version_id: 'committed-hotel-version',
      change_summary: '酒店行程已保存', hotel_return_explanation: '每天返回所选酒店',
    },
    finalization_job: { id: 'final-job', status: 'succeeded', error_code: null },
    meal_completion: {
      status: 'disabled' as const, run_id: null,
      result_trip_version_id: 'committed-hotel-version', error_code: 'restaurant_disabled',
    },
    pending: { enrichment: false, final_hotel: false, final_trip_version: false },
  }
  await installThinFlowGetter(page, session, disabled)
  await page.goto(`/hotel-flow/${session}`)
  await expect(page.getByTestId('hotel-thin-completed')).toBeVisible()
  await expect(page.getByTestId('hotel-thin-meals-disabled')).toBeVisible()
  await expect(page.getByTestId('hotel-thin-retry-meals')).toHaveCount(0)
})

test('thin flow retries enrichment after a failed job and reaches candidates', async ({ page }) => {
  const session = 'enrichment-retry-session'
  const failed = {
    ...readyFlow(session, 0),
    stage: 'enrichment_failed' as const,
    status: 'failed' as const,
    shortlist: null,
    enrichment_job: { id: 'enrichment-job', status: 'failed', error_code: 'thin_enrichment_failed' },
    batch: { ...readyFlow(session, 0).batch!, status: 'processing' as const, failure_code: 'thin_enrichment_failed' },
    pending: { enrichment: false, final_hotel: false, final_trip_version: false },
  }
  const state = await installThinFlowGetter(page, session, failed, current => {
    if (current.flow.stage === 'enrichment_processing' && current.reads >= 3) current.flow = readyFlow(session)
  })
  let retryCalls = 0
  await page.route(`**/api/hotel-flow/${session}/retry-enrichment`, async route => {
    retryCalls += 1
    expect(route.request().postDataJSON()).toEqual({ expected_digest: digestAfterEdit })
    state.flow = {
      ...state.flow,
      stage: 'enrichment_processing',
      status: 'running',
      enrichment_job: { id: 'enrichment-job', status: 'queued', error_code: null },
      pending: { ...state.flow.pending, enrichment: true },
    }
    return jsonRoute(route, { session_id: session, batch_id: 'batch-thin', digest: digestAfterEdit, reused: false, stage: 'names_confirmed_waiting_enrichment' }, 202)
  })
  await page.goto(`/hotel-flow/${session}`)
  await expect(page.getByTestId('hotel-thin-enrichment-failed')).toBeVisible()
  await page.getByTestId('hotel-thin-retry-enrichment').click()
  await expect(page.getByTestId('hotel-thin-candidates-step')).toBeVisible({ timeout: 7_000 })
  await expect.poll(() => retryCalls).toBe(1)
  expect(state.reads).toBeGreaterThanOrEqual(3)
})

test('thin flow caps candidates at five and retries the same final hotel after failure', async ({ page }) => {
  const session = 'final-retry-session'
  const state = await installThinFlowGetter(page, session, readyFlow(session, 5))
  let finalCalls = 0
  let finalizationReads = 0
  const finalPayloads: Array<Record<string, unknown>> = []
  await page.route(`**/api/hotel-flow/${session}/final-hotel`, async route => {
    finalCalls += 1
    finalizationReads = 0
    finalPayloads.push(route.request().postDataJSON() as Record<string, unknown>)
    expect(route.request().postDataJSON()).toMatchObject({
      selection_token: 'selection-token-3',
      expected_shortlist_id: shortlistId,
      expected_digest: shortlistDigest,
    })
    state.flow = {
      ...state.flow,
      stage: 'finalization_waiting',
      status: 'running',
      final_selection: { status: 'waiting', selection_token: 'selection-token-3', result_trip_version_id: null, change_summary: null, hotel_return_explanation: null },
      finalization_job: { id: 'final-job', status: 'queued', error_code: null },
      pending: { ...state.flow.pending, final_hotel: true, final_trip_version: true },
    }
    return jsonRoute(route, { confirmation_id: 'confirmation-thin', job_id: 'final-job', stage: 'finalization_waiting', reused: false }, 202)
  })
  const failed = {
    ...state.flow,
    stage: 'finalization_failed' as const,
    status: 'failed' as const,
    final_selection: { status: 'failed', selection_token: 'selection-token-3', result_trip_version_id: null, change_summary: null, hotel_return_explanation: null },
    finalization_job: { id: 'final-job', status: 'failed', error_code: 'finalization_failed' },
    pending: { enrichment: false, final_hotel: false, final_trip_version: false },
  }
  const completed = {
    ...state.flow,
    stage: 'completed' as const,
    status: 'completed' as const,
    final_selection: { status: 'completed', selection_token: 'selection-token-3', result_trip_version_id: 'result-version-thin', change_summary: '已写入最终酒店', hotel_return_explanation: '酒店位置已用于生成行程。' },
    finalization_job: { id: 'final-job', status: 'succeeded', error_code: null },
    pending: { enrichment: false, final_hotel: false, final_trip_version: false },
  }
  await page.route(`**/api/hotel-flow/${session}`, route => {
    if (route.request().method() !== 'GET') return route.continue()
    state.reads += 1
    if (state.flow.stage === 'finalization_waiting') {
      finalizationReads += 1
      if (finalizationReads >= 2) state.flow = finalCalls === 1 ? failed : completed
    }
    return jsonRoute(route, state.flow)
  })
  await page.goto(`/hotel-flow/${session}`)
  await expect(page.getByTestId('hotel-thin-candidates-step')).toBeVisible()
  await expect(page.getByTestId('hotel-thin-candidate-5')).toBeVisible()
  await expect(page.getByTestId('hotel-thin-candidate-6')).toHaveCount(0)
  await page.getByTestId('hotel-thin-choose-candidate-3').click()
  await page.getByTestId('hotel-thin-final-submit').click()
  await expect(page.getByTestId('hotel-thin-final-waiting')).toBeVisible()
  await expect(page.getByTestId('hotel-thin-final-failed')).toBeVisible({ timeout: 5_000 })
  await page.getByTestId('hotel-thin-retry-final').click()
  await expect(page.getByTestId('hotel-thin-completed')).toBeVisible({ timeout: 5_000 })
  await expect(page.getByTestId('hotel-thin-completed-summary')).toHaveText('已写入最终酒店')
  await expect(page.getByTestId('hotel-thin-completed-explanation')).toHaveText('酒店位置已用于生成行程。')
  expect(finalCalls).toBe(2)
  expect(finalPayloads).toHaveLength(2)
  expect(finalPayloads[0]).toEqual(finalPayloads[1])

  await page.route('**/api/trips/trip-final-retry-session', route => jsonRoute(route, { data: resultTrip }))
  await page.route('**/health', route => jsonRoute(route, { status: 'healthy', capabilities: { hotel_thin_flow_enabled: false } }))
  await page.getByTestId('hotel-thin-view-result').click()
  await expect(page).toHaveURL(/\/trips\/trip-final-retry-session$/)
})

for (const width of [360, 390, 768, 1280, 1440]) {
  test(`thin hotel flow adapts strategy and candidate grids at ${width}px`, async ({ page }) => {
    const errors: string[] = []
    page.on('console', message => {
      if (message.type() === 'error') errors.push(message.text())
    })
    const session = `layout-${width}`
    await installThinFlowGetter(page, session, readyFlow(session, 5))
    await page.setViewportSize({ width, height: 900 })
    await page.goto(`/hotel-flow/${session}`)
    await expect(page.getByTestId('hotel-thin-names-step')).toBeVisible()
    await expect(page.getByTestId('hotel-thin-candidates-step')).toBeVisible()
    await expect(page.getByRole('heading', { name: longHotelName })).toBeVisible()

    const cardBoxes = async (selector: string) => page.locator(selector).evaluateAll(elements => elements.map(element => {
      const rect = element.getBoundingClientRect()
      return { x: Math.round(rect.x), y: Math.round(rect.y), width: rect.width, height: rect.height }
    }))
    const areaBoxes = await cardBoxes('.area-card')
    const candidateBoxes = await cardBoxes('.candidate-card')
    const expectedColumns = width >= 1200 ? 3 : width >= 680 ? 2 : 1
    expect(areaBoxes).toHaveLength(3)
    expect(candidateBoxes).toHaveLength(5)
    expect(new Set(areaBoxes.map(box => box.x)).size).toBe(expectedColumns)
    expect(new Set(candidateBoxes.map(box => box.x)).size).toBe(expectedColumns)
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true)
    const flowWidth = (await page.locator('.thin-flow-page').boundingBox())?.width
    expect(flowWidth).toBeDefined()
    if (width >= 1200) {
      expect(flowWidth).toBeGreaterThan(1100)
      expect(flowWidth).toBeLessThanOrEqual(1320)
    }
    expect((await page.getByTestId('hotel-thin-name-0').boundingBox())?.width).toBeGreaterThan(180)
    for (const height of await page.locator('button').evaluateAll(buttons => buttons.map(button => button.getBoundingClientRect().height))) {
      expect(height).toBeGreaterThanOrEqual(44)
    }
    expect(await page.locator('.stage-item[aria-current="step"]').count()).toBe(1)
    expect(await page.locator('.stage-list').evaluate(element => getComputedStyle(element).position)).toBe('sticky')
    if (width >= 901) {
      const upload = await page.getByTestId('hotel-thin-upload-step').boundingBox()
      const names = await page.getByTestId('hotel-thin-names-step').boundingBox()
      expect(upload).not.toBeNull()
      expect(names).not.toBeNull()
      expect(names!.x).toBeGreaterThan(upload!.x)
      expect(Math.abs(names!.y - upload!.y)).toBeLessThanOrEqual(1)
    }
    const visibleText = await page.locator('body').innerText()
    expect(visibleText).not.toMatch(/(?:切片|证据|问题|短名单|批次|evidence|issue|slice|digest|enrichment|finalization|trip_version|shortlist|job)/i)
    expect(errors).toEqual([])
  })
}
