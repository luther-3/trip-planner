import { expect, test } from '@playwright/test'
import { realFixture } from '../real-fixture.ts'

const { baseURL } = realFixture('mobile')
test.use({ baseURL })
const password = process.env.E2E_PASSWORD || 'local-test-password'

for (const width of [360, 390, 768]) {
  test(`login and home fit ${width}px without horizontal overflow`, async ({ page }) => {
    await page.setViewportSize({ width, height: 900 })
    await page.goto('/')
    await expect(page).toHaveURL(/\/login\?redirect=/)
    await expect(page.getByRole('heading', { name: '访问旅行助手' })).toBeVisible()
    const loginButton = page.locator('button[type="submit"]')
    expect((await loginButton.boundingBox())?.height).toBeGreaterThanOrEqual(44)
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true)
    await page.getByLabel('共享密码').fill(password)
    await loginButton.click()
    await expect.poll(() => new URL(page.url()).pathname).toBe('/')
    await expect(page.locator('.page-title')).toContainText('把想去的地方')
    expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true)
    expect(page.url()).not.toContain('localhost')
  })
}

test('saved trip renders a local QR code without horizontal overflow', async ({ page }) => {
  const tripId = process.env.E2E_TRIP_ID
  test.skip(!tripId, 'E2E_TRIP_ID is required for the saved-trip check')
  await page.setViewportSize({ width: 360, height: 900 })
  await page.goto('/login')
  await page.getByLabel('共享密码').fill(password)
  await page.locator('button[type="submit"]').click()
  await expect.poll(() => new URL(page.url()).pathname).toBe('/')
  await page.goto(`/trips/${tripId}`)
  await expect(page.getByText('杭州旅行计划', { exact: true })).toBeVisible()
  await page.getByRole('button', { name: '📱 手机打开' }).click()
  const qr = page.getByRole('img', { name: '行程链接二维码' })
  await expect(qr).toBeVisible()
  expect(await qr.getAttribute('src')).toMatch(/^data:image\/png;base64,/)
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true)
})

test('knowledge inbox handles text, four compressed screenshots, recycle and restore on mobile', async ({ page }) => {
  await page.setViewportSize({ width: 360, height: 900 })
  await page.goto('/login')
  await page.getByLabel('共享密码').fill(password)
  await page.locator('button[type="submit"]').click()
  await expect.poll(() => new URL(page.url()).pathname).toBe('/')
  await page.goto('/knowledge')
  await expect(page.getByRole('heading', { name: '知识收件箱' })).toBeVisible()
  await page.getByPlaceholder('直接粘贴你认为可信的攻略、推荐或帖子内容').fill('西湖很适合傍晚散步')
  await page.getByPlaceholder('例如：杭州').first().fill('杭州')
  await page.getByRole('button', { name: '保存并开始处理' }).click()
  await expect(page).toHaveURL(/\/knowledge\/[0-9a-f-]{36}$/)
  await expect(page.getByText('资料已可靠保存，等待处理服务启用。')).toBeVisible()
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true)

  await page.goto('/knowledge')
  await page.getByRole('tab', { name: '上传截图' }).click()
  await page.locator('input[type="file"]').evaluate(async input => {
    const transfer = new DataTransfer()
    for (const color of ['#ef4444', '#22c55e', '#3b82f6', '#eab308']) {
      const canvas = document.createElement('canvas')
      canvas.width = 3000
      canvas.height = 1000
      const context = canvas.getContext('2d')!
      context.fillStyle = color
      context.fillRect(0, 0, canvas.width, canvas.height)
      const blob = await new Promise<Blob>((resolve, reject) =>
        canvas.toBlob(value => value ? resolve(value) : reject(new Error('fixture failed')), 'image/jpeg', .9)
      )
      transfer.items.add(new File([blob], `${color.slice(1)}.jpg`, { type: 'image/jpeg' }))
    }
    ;(input as HTMLInputElement).files = transfer.files
    input.dispatchEvent(new Event('change', { bubbles: true }))
  })
  await expect(page.getByText('ef4444.jpg')).toBeVisible()
  await page.getByRole('button', { name: '压缩、保存并开始处理' }).click()
  await expect(page).toHaveURL(/\/knowledge\/[0-9a-f-]{36}$/)
  const screenshots = page.getByRole('img', { name: /原始截图/ })
  await expect(screenshots).toHaveCount(4)
  for (let index = 0; index < 4; index++) {
    await expect.poll(() => screenshots.nth(index).evaluate(image => (image as HTMLImageElement).naturalWidth)).toBe(2500)
  }
  await page.getByRole('button', { name: '移入回收站' }).click()
  await page.getByRole('button', { name: 'OK', exact: true }).click()
  await expect(page).toHaveURL('/knowledge/recycle-bin')
  await page.getByRole('button', { name: /恢\s*复/ }).click()
  await expect(page.getByText('回收站为空')).toBeVisible()
  expect(page.url()).not.toContain('localhost')
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true)
})
