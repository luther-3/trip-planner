import { expect, test } from '@playwright/test'
import { readFile } from 'node:fs/promises'

test('mobile home keeps the offline entry and makes no automatic online request on cold start', async ({ page }) => {
  const apiRequests: string[] = []
  page.on('request', request => {
    const pathname = new URL(request.url()).pathname
    if (pathname.startsWith('/api/') || pathname === '/health') apiRequests.push(`${request.method()} ${pathname}`)
  })
  await page.route('**/api/**', route => route.abort())
  await page.route('**/health', route => route.abort())
  await page.setViewportSize({ width: 390, height: 844 })
  await page.goto('/mobile')
  await expect(page.getByTestId('open-online-workbench')).toBeVisible()
  await expect(page.getByTestId('open-online-workbench')).toBeDisabled()
  await expect(page.getByTestId('connection-state')).toHaveText('未连接')
  await expect(page.getByText('已保存的行程可在本地打开')).toBeVisible()
  await expect(page.getByTestId('open-mobile-inbox')).toBeVisible()
  await expect(page.getByTestId('logout-web-session')).toHaveCount(0)
  const workbenchText = await page.locator('section[aria-labelledby="online-workbench-title"]').innerText()
  expect(workbenchText).toContain('电脑在线时，可在 App 内完成规划和酒店选择')
  expect(workbenchText).toContain('断开 App 连接不会自动退出网页')
  expect(workbenchText).not.toMatch(/M0|状态通知|浏览器已返回/)
  const mobileHomeSource = await readFile(new URL('../../src/views/MobileHome.vue', import.meta.url), 'utf8')
  expect(mobileHomeSource).not.toMatch(/M0|状态通知|浏览器已返回/)
  await expect.poll(() => apiRequests).toEqual([])
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true)
})

test('ordinary web logout calls the existing endpoint, verifies protected-route rejection, and stays honest on failure', async ({ page }) => {
  let authenticated = true
  let failLogout = true
  const logoutRequests: Array<{ method: string; cookie?: string }> = []
  await page.context().addCookies([{ name: 'session', value: 'workbench-cookie', url: 'http://127.0.0.1:5182' }])
  await page.route('**/api/auth/session', async route => {
    await route.fulfill({ status: authenticated ? 200 : 401, json: authenticated ? { authenticated: true } : { detail: 'login required' } })
  })
  await page.route('**/api/auth/logout', async route => {
    logoutRequests.push({ method: route.request().method(), cookie: route.request().headers().cookie })
    if (failLogout) {
      await route.fulfill({ status: 500, json: { detail: 'logout unavailable' } })
      return
    }
    authenticated = false
    await route.fulfill({ status: 200, json: { logged_out: true } })
  })

  await page.setViewportSize({ width: 360, height: 800 })
  await page.goto('/')
  const logoutButton = page.getByRole('button', { name: '退出网页登录' })
  await expect(logoutButton).toBeVisible()
  expect((await logoutButton.boundingBox())?.height).toBeGreaterThanOrEqual(44)
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true)
  await logoutButton.click()
  await expect(page).toHaveURL(/\/$/)
  await expect(page.getByRole('alert')).toContainText('退出失败')
  await expect(page.getByRole('button', { name: '退出网页登录' })).toBeVisible()
  expect(logoutRequests).toHaveLength(1)
  expect(logoutRequests[0]).toMatchObject({ method: 'POST' })
  expect(logoutRequests[0]?.cookie).toContain('session=workbench-cookie')

  failLogout = false
  await page.getByRole('button', { name: '退出网页登录' }).click()
  await expect(page).toHaveURL(/\/login$/)
  await expect(page.getByRole('heading', { name: '访问旅行助手' })).toBeVisible()
  await expect(page.getByRole('button', { name: '退出网页登录' })).toHaveCount(0)
  expect(logoutRequests).toHaveLength(2)

  await page.goto('/')
  await expect(page).toHaveURL(/\/login\?redirect=/)
  expect(logoutRequests[1]?.method).toBe('POST')
})
