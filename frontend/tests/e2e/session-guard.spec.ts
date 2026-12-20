import { expect, test } from '@playwright/test'

const target = '/knowledge?view=recent#saved'

test('only a confirmed 401 opens the password login and preserves the complete target', async ({ page }) => {
  let sessionChecks = 0
  await page.route('**/api/auth/session', async route => {
    sessionChecks += 1
    await route.fulfill({ status: 401, json: { detail: 'login required' } })
  })

  await page.goto(target)
  await expect(page).toHaveURL(/\/login\?/)

  const current = new URL(page.url())
  expect(current.pathname).toBe('/login')
  expect(current.searchParams.get('redirect')).toBe(target)
  expect(current.searchParams.has('session')).toBe(false)
  await expect(page.getByRole('heading', { name: '访问旅行助手' })).toBeVisible()
  await expect(page.locator('button[type="submit"]')).toBeVisible()
  await expect(page.getByTestId('session-connection-error')).toHaveCount(0)
  expect(sessionChecks).toBe(1)
})

test('a session-probe 401 during SPA navigation from A to B redirects to B, not the old page', async ({ page }) => {
  let sessionChecks = 0
  await page.route('**/api/auth/session', async route => {
    sessionChecks += 1
    await route.fulfill({
      status: sessionChecks === 1 ? 200 : 401,
      json: sessionChecks === 1 ? { authenticated: true } : { detail: 'login required' },
    })
  })

  await page.goto('/knowledge')
  await expect(page).toHaveURL(/\/knowledge$/)
  await page.getByRole('navigation', { name: '主要导航' }).getByRole('link', { name: '酒店审核', exact: true }).click()
  await expect(page).toHaveURL(/\/login\?/)

  const current = new URL(page.url())
  expect(current.pathname).toBe('/login')
  expect(current.searchParams.get('redirect')).toBe('/hotel-reviews')
  expect(current.searchParams.has('session')).toBe(false)
  expect(sessionChecks).toBe(2)
})

test('a business-endpoint 401 still uses the global authentication redirect', async ({ page }) => {
  await page.route('**/api/auth/session', route => route.fulfill({ status: 200, json: { authenticated: true } }))
  await page.route('**/api/knowledge/items**', route => route.fulfill({ status: 401, json: { detail: 'login required' } }))

  await page.goto('/knowledge')

  await expect(page).toHaveURL(/\/login\?redirect=/)
  expect(new URL(page.url()).searchParams.get('redirect')).toBe('/knowledge')
})

for (const networkFailure of ['failed', 'timedout'] as const) {
  test(`${networkFailure} session checks show a retry for the original destination`, async ({ page }) => {
    let sessionChecks = 0
    await page.route('**/api/auth/session', async route => {
      sessionChecks += 1
      if (sessionChecks === 1) {
        await route.abort(networkFailure)
        return
      }
      await route.fulfill({ status: 200, json: { authenticated: true } })
    })

    await page.goto(target)
    await expect(page).toHaveURL(/\/login\?/)

    let current = new URL(page.url())
    expect(current.pathname).toBe('/login')
    expect(current.searchParams.get('redirect')).toBe(target)
    expect(current.searchParams.get('session')).toBe('unavailable')
    await expect(page.getByTestId('session-connection-error')).toBeVisible()
    await expect(page.getByTestId('retry-session-check')).toBeVisible()
    await expect(page.locator('button[type="submit"]')).toHaveCount(0)

    await page.getByTestId('retry-session-check').click()
    await expect(page).toHaveURL(new URL(target, page.url()).href)
    current = new URL(page.url())
    expect(`${current.pathname}${current.search}${current.hash}`).toBe(target)
    expect(sessionChecks).toBe(2)
  })
}

test('the isolated no-proxy QA 503 is a connection failure and retry resumes the same target', async ({ page }) => {
  const sessionStatuses: number[] = []
  page.on('response', response => {
    if (new URL(response.url()).pathname === '/api/auth/session') sessionStatuses.push(response.status())
  })

  // The isolated QA server returns 503 for unmocked API requests and never proxies them.
  await page.goto(target)
  await expect(page).toHaveURL(/\/login\?/)

  let current = new URL(page.url())
  expect(current.pathname).toBe('/login')
  expect(current.searchParams.get('redirect')).toBe(target)
  expect(current.searchParams.get('session')).toBe('unavailable')
  await expect(page.getByTestId('session-connection-error')).toBeVisible()
  expect(sessionStatuses).toEqual([503])

  await page.route('**/api/auth/session', route => route.fulfill({ status: 200, json: { authenticated: true } }))
  await page.getByTestId('retry-session-check').click()
  await expect(page).toHaveURL(new URL(target, page.url()).href)
  current = new URL(page.url())
  expect(`${current.pathname}${current.search}${current.hash}`).toBe(target)
  expect(sessionStatuses).toEqual([503, 200])
})

test('the anonymous mobile entry remains usable without a web-session request', async ({ page }) => {
  let sessionChecks = 0
  page.on('request', request => {
    if (new URL(request.url()).pathname === '/api/auth/session') sessionChecks += 1
  })

  await page.goto('/mobile')

  await expect(page).toHaveURL(/\/mobile$/)
  await expect(page.getByText('已保存的行程可在本地打开')).toBeVisible()
  expect(sessionChecks).toBe(0)
})
