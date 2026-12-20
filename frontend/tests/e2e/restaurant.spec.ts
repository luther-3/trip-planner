import { expect, test } from '@playwright/test'

test('restaurant preferences, polling, choices, evidence, areas and readiness use current version', async ({ page }) => {
  await page.route('**/api/auth/session', r => r.fulfill({ json: { authenticated: true } }))
  await page.route('**/api/trips/trip-r/versions', r => r.fulfill({ json: [{ trip_version_id: 'old', version_no: 1, is_current: false }, { trip_version_id: 'current', version_no: 2, is_current: true }] }))
  let created = false; let polls = 0; let choice: string | undefined; let readinessBody: any; let readinessPolls = 0
  const anchor = { id: 'a1', display_name: '本地餐厅', day_pointer: 'day-1', meal_segment: 'dinner', detour_seconds: 20, reason: '沿途', choice: null, candidate: { display_name: '本地餐厅', dynamic_status: 'unknown', reservation_status: 'unknown', evidence: [{ value_summary: '晚餐营业', source_kind: 'official', captured_at: '2026-08-01' }] } }
  await page.route('**/api/trips/trip-r/restaurants/current', r => { if (!created) return r.fulfill({ status: 404, json: { detail: {} } }); polls++; const status = polls < 2 ? 'queued' : polls < 3 ? 'running' : 'ready'; return r.fulfill({ json: { id: 'run-1', status, trip_version_id: 'current', anchors: [{ ...anchor, choice }], areas: [{ id: 'area-1', label: '灵活用餐区域', day_pointer: 'day-1', kind: 'fallback', radius_meters: 500, nearby_poi_count: 6, knowledge_match_count: 2 }] } }) })
  await page.route('**/api/trips/trip-r/restaurant-runs', r => { created = true; expect(r.request().postDataJSON()).toMatchObject({ expected_trip_version_id: 'current', budget_per_person_minor: 18800, party_size: 3, dietary_restrictions: ['素食'], preferred_tags: ['本地'], avoid_tags: ['排队'] }); return r.fulfill({ status: 202, json: { run_id: 'run-1', status: 'queued' } }) })
  await page.route('**/api/restaurant-anchors/a1/events', r => { choice = r.request().postDataJSON().event_type; return r.fulfill({ json: { created: true } }) })
  await page.route('**/api/trips/trip-r/readiness-runs', r => { readinessBody = r.request().postDataJSON(); return r.fulfill({ status: 202, json: { run_id: 'ready-1', status: 'queued' } }) })
  await page.route('**/api/readiness-runs/ready-1', r => { readinessPolls++; const status = readinessPolls === 1 ? 'queued' : readinessPolls === 2 ? 'running' : 'ready'; return r.fulfill({ json: { id: 'ready-1', status, trip_id: 'trip-r', trip_version_id: 'current', is_current_trip_version: true, actions: status === 'ready' ? [{ id: 'restaurant-action', title: '确认本地餐厅预约', description: '核对餐厅预约要求', severity: 'important', progress: 'pending', action_type: 'requirement_check', evidence: [], materials: [] }] : [] } }) })
  await page.goto('/trips/trip-r/restaurants')
  const inputs = page.locator('form input'); await inputs.nth(0).fill('188'); await inputs.nth(1).fill('3'); await inputs.nth(2).fill('素食'); await inputs.nth(3).fill('本地'); await inputs.nth(4).fill('排队'); await page.locator('form button').click()
  await expect(page.getByText('本地餐厅', { exact: true })).toBeVisible({ timeout: 10000 }); await expect(page.getByText(/灵活用餐区域/)).toBeVisible()
  await page.locator('.restaurant-card button').first().click(); await page.locator('.readiness-button').click(); await expect(page).toHaveURL(/\/readiness\?run=ready-1/)
  await expect(page.getByText('确认本地餐厅预约')).toBeVisible({ timeout: 10000 }); expect(readinessBody.expected_trip_version_id).toBe('current')
})

test('lightweight meal options are shown by meal and keep legacy choice controls hidden', async ({ page }) => {
  await page.route('**/api/auth/session', r => r.fulfill({ json: { authenticated: true } }))
  await page.route('**/api/trips/light-trip/restaurants/current', r => r.fulfill({ json: {
    id: 'light-run', status: 'partial', trip_version_id: 'current',
    meal_options: [
      { day_pointer: '/days/0', meal_segment: 'lunch', display_name: '本地小面', cuisine_type: '小面', source_kind: 'local_knowledge', verification_status: 'exact_poi', area_label: '景点附近', risks: ['临行确认', '本餐核验候选不足，跨餐次复用；同名全程最多两次'] },
      { day_pointer: '/days/0', meal_segment: 'lunch', display_name: '模型江湖菜', cuisine_type: '江湖菜', source_kind: 'llm', verification_status: 'brand_area', area_label: '解放碑', risks: ['多分店'] },
      { day_pointer: '/days/0', meal_segment: 'dinner', display_name: '本地火锅', cuisine_type: '火锅', source_kind: 'local_knowledge', verification_status: 'unverified', area_label: '酒店附近', risks: ['临行确认'] },
    ],
    breakfast_options: [{ day_pointer: '/days/0', meal_segment: 'breakfast', display_name: '酒店附近早餐：豆花、面食或包点', cuisine_type: '早餐', source_kind: 'system_rule', area_label: '最终酒店附近' }],
  } }))
  await page.goto('/trips/light-trip/restaurants')
  await expect(page.getByText('本地小面', { exact: true })).toBeVisible()
  await expect(page.getByText('第1天 · 午餐')).toBeVisible()
  await expect(page.locator('body')).not.toContainText('本餐核验候选不足')
  await expect(page.getByText('模型江湖菜', { exact: true })).toBeVisible()
  await expect(page.getByText('本地火锅', { exact: true })).toBeVisible()
  await expect(page.getByText('待核查', { exact: true })).toBeVisible()
  await expect(page.getByText('早餐提示', { exact: true })).toBeVisible()
  await expect(page.getByRole('button', { name: '接受' })).toHaveCount(0)
  await expect(page.getByRole('button', { name: '调整饮食偏好' })).toBeVisible()
})

test('saved itinerary refreshes meals without repeating hotel workflow', async ({ page }) => {
  await page.setViewportSize({ width: 390, height: 900 })
  await page.route('**/api/auth/session', r => r.fulfill({ json: { authenticated: true } }))
  await page.route('**/health', r => r.fulfill({ json: { status: 'healthy', capabilities: { restaurant_enabled: true } } }))
  await page.route('**/api/trips/refresh-trip/versions', r => r.fulfill({ json: [{ trip_version_id: 'current', version_no: 2, is_current: true }] }))
  let updated = false
  let requestBody: unknown
  let requests = 0
  let polls = 0
  let hotelCalls = 0
  let allowCompletion = false
  await page.route('**/api/trips/refresh-trip/restaurants/current', r => requests
    ? r.fulfill({ json: { id: 'refresh-run', status: 'running', config: { project_meals: true }, summary: {} } })
    : r.fulfill({ status: 404, json: {} }))
  const hotel = { name: '已选酒店', address: '酒店地址', location: { longitude: 106.55, latitude: 29.55 }, type: '酒店', price_range: '', rating: 0, distance: '' }
  await page.route('**/api/trips/refresh-trip', r => r.fulfill({ json: {
    success: true, trip_id: 'refresh-trip',
    data: { city: '重庆', start_date: '2026-10-01', end_date: '2026-10-01', overall_suggestions: '原建议', days: [{
      day_index: 0, date: '2026-10-01', description: '原行程', transportation: '公共交通', accommodation: '已选酒店', hotel,
      attractions: [{ name: '保留景点', address: '景点地址', location: { longitude: 106.55, latitude: 29.55 }, visit_duration: 60, description: '原景点', ticket_price: 0 }],
      meals: updated ? [{ type: 'lunch', name: '更新后的餐厅', description: '本地资料，门店待确认', estimated_cost: 0 }] : [{ type: 'lunch', name: '旧餐食', description: '旧结果', estimated_cost: 0 }],
    }] }, planning: { legacy: true, status: 'legacy', sources: [] },
  } }))
  await page.route('**/api/trips/refresh-trip/meal-refresh', r => {
    requests++; requestBody = r.request().postDataJSON()
    return r.fulfill({ status: 202, json: { run_id: 'refresh-run', status: 'queued' } })
  })
  await page.route('**/api/restaurant-runs/refresh-run', r => {
    polls++
    if (allowCompletion) updated = true
    return r.fulfill({ json: { id: 'refresh-run', status: updated ? 'partial' : 'running', summary: updated ? { meal_projection: { status: 'ready', result_trip_version_id: 'new-version' } } : {} } })
  })
  await page.route('**/api/**/hotel-flow**', r => { hotelCalls++; return r.abort() })
  await page.goto('/trips/refresh-trip')
  await expect(page.getByTestId('refresh-meals')).toBeEnabled()
  await page.getByTestId('refresh-meals').click()
  await expect(page.getByTestId('refresh-meals')).toBeDisabled()
  await page.reload()
  allowCompletion = true
  await expect(page.getByTestId('meal-refresh-notice')).toContainText('餐食已更新', { timeout: 10000 })
  await expect(page.getByRole('cell', { name: /更新后的餐厅/ })).toBeVisible()
  await expect(page.getByRole('cell', { name: /旧餐食/ })).toHaveCount(0)
  await expect(page.getByText('保留景点', { exact: true }).first()).toBeVisible()
  await expect(page.getByText('已选酒店', { exact: true }).first()).toBeVisible()
  expect(requestBody).toEqual({ expected_trip_version_id: 'current' })
  expect(requests).toBe(1)
  expect(hotelCalls).toBe(0)
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true)
})
