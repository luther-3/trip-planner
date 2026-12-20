import { expect, test, type Page, type Route } from '@playwright/test'

const jsonRoute = (route: Route, body: unknown, status = 200) =>
  route.fulfill({ status, contentType: 'application/json', body: JSON.stringify(body) })

async function authenticate(page: Page) {
  await page.route('**/api/auth/session', route => jsonRoute(route, { authenticated: true }))
}

for (const width of [390, 1280, 1440]) {
  test(`journey home uses intentional responsive layout at ${width}px`, async ({ page }) => {
    await authenticate(page)
    await page.setViewportSize({ width, height: 960 })
    await page.goto('/')
    await expect(page.getByText('行旅计划', { exact: true }).first()).toBeVisible()
    await expect(page.locator('.page-title')).toContainText('把想去的地方')
    await expect(page.locator('body')).not.toContainText('HelloAgents')
    const hero = await page.locator('.page-header').boundingBox()
    const form = await page.locator('.form-card').boundingBox()
    expect(hero).not.toBeNull()
    expect(form).not.toBeNull()
    if (width >= 1280) {
      expect(form!.x).toBeGreaterThan(hero!.x + hero!.width - 20)
    } else {
      expect(form!.y).toBeGreaterThan(hero!.y + hero!.height)
    }
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true)
  })
}

for (const width of [390, 1280]) {
  test(`saved trip replaces untrusted attraction photos at ${width}px`, async ({ page }) => {
    await authenticate(page)
    let photoCalls = 0
    await page.route('**/health', route => jsonRoute(route, { status: 'healthy', capabilities: {} }))
    await page.route('**/api/poi/photo**', route => { photoCalls += 1; return route.abort() })
    await page.route('**/api/trips/ui-trip', route => jsonRoute(route, {
      success: true,
      trip_id: 'ui-trip',
      data: {
        city: '重庆', start_date: '2026-10-01', end_date: '2026-10-01',
        weather_info: [{
          date: '2026-10-01', day_weather: '多云', night_weather: '晴',
          day_temp: 24, night_temp: 18, wind_direction: '东风', wind_power: '2级',
        }],
        budget: { total_attractions: 100, total_hotels: 400, total_meals: 200, total_transportation: 50, total: 750 },
        overall_suggestions: '慢慢走，认真看。',
        days: [{
          date: '2026-10-01', day_index: 0, description: '山城步行',
          transportation: '轨道交通', accommodation: '待选', meals: [],
          attractions: [{
            name: '重庆中国三峡博物馆', address: '重庆市渝中区人民路236号',
            location: { longitude: 106.55, latitude: 29.56 }, visit_duration: 120,
            description: '了解重庆历史与三峡文化。', ticket_price: 0,
          }],
        }],
      },
      planning: { status: 'legacy', legacy: true, sources: [] },
    }))
    await page.setViewportSize({ width, height: 960 })
    await page.goto('/trips/ui-trip')
    await expect(page.getByRole('heading', { name: '重庆 · 1 日行程' })).toBeVisible()
    await expect(page.locator('.attraction-index-card')).toBeVisible()
    await expect(page.getByTestId('planning-detail')).toBeVisible()
    await expect(page.getByTestId('budget-detail')).toHaveCount(0)
    await expect(page.getByText('预估总费用')).toHaveCount(0)
    await expect(page.getByTestId('weather-detail')).toBeVisible()
    const hero = await page.locator('.trip-hero').boundingBox()
    const days = await page.locator('.days-card').boundingBox()
    const map = await page.locator('.top-info-section').boundingBox()
    expect(hero && days && map).toBeTruthy()
    expect(days!.y).toBeGreaterThan(hero!.y)
    expect(map!.y).toBeGreaterThan(days!.y)
    if (width >= 1280) {
      await expect(page.locator('.side-nav')).toBeVisible()
      await expect(page.locator('.side-nav').getByText('预算明细')).toHaveCount(0)
    } else await expect(page.locator('.side-nav')).toBeHidden()
    await expect(page.locator('.attraction-image')).toHaveCount(0)
    expect(photoCalls).toBe(0)
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true)
  })
}

for (const width of [390, 1280]) {
  test(`restaurant meal groups use the shared responsive layout at ${width}px`, async ({ page }) => {
    await authenticate(page)
    await page.route('**/api/trips/ui-trip/restaurants/current', route => jsonRoute(route, {
      id: 'meal-run', status: 'ready', trip_version_id: 'current',
      meal_options: [
        { day_pointer: '/days/0', meal_segment: 'lunch', display_name: '重庆小面', cuisine_type: '面食', source_kind: 'local_knowledge', verification_status: 'exact_poi', area_label: '解放碑附近', risks: [] },
        { day_pointer: '/days/0', meal_segment: 'dinner', display_name: '江湖菜', cuisine_type: '重庆菜', source_kind: 'llm', verification_status: 'brand_area', area_label: '较场口附近', risks: [] },
      ],
      breakfast_options: [],
    }))
    await page.setViewportSize({ width, height: 960 })
    await page.goto('/trips/ui-trip/restaurants')
    await expect(page.getByRole('heading', { name: '餐厅建议' })).toBeVisible()
    const cards = page.locator('.meal-group')
    await expect(cards).toHaveCount(2)
    const boxes = await cards.evaluateAll(items => items.map(item => {
      const rect = item.getBoundingClientRect()
      return { x: rect.x, y: rect.y }
    }))
    if (width >= 1280) expect(Math.abs(boxes[0].y - boxes[1].y)).toBeLessThan(2)
    else expect(boxes[1].y).toBeGreaterThan(boxes[0].y)
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true)
  })
}
