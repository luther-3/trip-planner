import { createHash } from 'node:crypto'
import { deflateSync } from 'node:zlib'
import { expect, test } from '@playwright/test'
import { realFixture } from '../real-fixture.ts'

// This test talks to a separately started real FastAPI app and its bundled
// dist on one origin. It intentionally installs no Playwright routes/mocks.
const { baseURL: SERVER_ORIGIN } = realFixture('m5')
const SERVER_URL = new URL(SERVER_ORIGIN)
const QA_PASSWORD = 'm5-isolated-qa-password'
const QA_IMAGE = makePng(2, 2)
const QA_IMAGE_SHA256 = createHash('sha256').update(QA_IMAGE).digest('hex')

interface M5FixtureState {
  items: Array<{ id: string; input_type: string; status: string; city_hint: string | null }>
  assets: Array<{
    id: string
    item_id: string
    sequence_no: number
    sha256: string
    byte_size: number
    mime_type: string
    actual_byte_size: number
    actual_sha256: string
  }>
  jobs: Array<{
    id: string
    item_id: string
    job_type: string
    status: string
    attempt_count: number
    max_attempts: number
    error_code: string | null
  }>
  integrity_check: string
  foreign_key_violations: unknown[]
  worker_background_started: boolean
  fake_provider_requests: number
}

test('M5 real same-origin Cookie workbench, multipart image persistence, logout, and M0 auth separation', async ({ page, request }, testInfo) => {
  test.setTimeout(120_000)

  const origin = SERVER_URL.origin
  const uploadRequests: string[] = []
  page.on('request', browserRequest => {
    const url = new URL(browserRequest.url())
    if (url.pathname === '/api/knowledge/items/images') {
      uploadRequests.push(`${browserRequest.method()} ${url.origin}${url.pathname}`)
    }
  })

  // A normal protected API request is denied before the browser owns a Cookie.
  const noSession = await request.get(`${origin}/api/knowledge/items`)
  expect(noSession.status()).toBe(401)

  await page.goto(`${origin}/`)
  await expect(page).toHaveURL(/\/login(?:\?|$)/)
  await expect(page.getByRole('heading', { name: '访问旅行助手' })).toBeVisible()

  const firstLoginResponsePromise = page.waitForResponse(response => {
    const url = new URL(response.url())
    return response.request().method() === 'POST' && url.pathname === '/api/auth/login'
  })
  await page.getByLabel('共享密码').fill(QA_PASSWORD)
  const loginButton = page.locator('.login-card form button[type="submit"]')
  await expect(loginButton).toHaveCount(1)
  await loginButton.click()
  const firstLoginResponse = await firstLoginResponsePromise
  expect(firstLoginResponse.status()).toBe(200)
  expect((await firstLoginResponse.allHeaders())['set-cookie']).toMatch(/HttpOnly/i)
  await expect(page).toHaveURL(`${origin}/`)
  await expect(page.getByRole('heading', { name: /把想去的地方/ })).toBeVisible()

  // The page is running in Playwright's ordinary system Chromium, not a
  // Capacitor host. A pure-JS shim may exist; only native-runtime mode matters.
  const runtime = await page.evaluate(() => {
    const capacitor = (window as Window & {
      Capacitor?: { isNativePlatform?: () => boolean }
    }).Capacitor
    return {
      nativePlatform: typeof capacitor?.isNativePlatform === 'function'
        ? capacitor.isNativePlatform()
        : false
    }
  })
  expect(runtime.nativePlatform).toBe(false)
  const jsCookie = await page.evaluate(() => document.cookie)
  expect(jsCookie).not.toContain('trip_session=')
  const browserCookie = (await page.context().cookies(origin)).find(cookie => cookie.name === 'trip_session')
  expect(browserCookie).toMatchObject({ httpOnly: true, sameSite: 'Strict' })

  // Keep one screenshot per requested viewport as independent output paths.
  for (const width of [360, 390, 1280]) {
    await page.setViewportSize({ width, height: width === 1280 ? 900 : 844 })
    await expect(page.getByRole('heading', { name: /把想去的地方/ })).toBeVisible()
    await page.screenshot({
      path: testInfo.outputPath(`m5-workbench-${width}.png`),
      fullPage: true
    })
  }

  // Obtain an actual temporary M0 Bearer through the existing connect route.
  // It must not authenticate an ordinary Cookie-protected web endpoint.
  const connectResponse = await request.post(`${origin}/api/mobile/connect`, {
    data: { password: QA_PASSWORD }
  })
  expect(connectResponse.status()).toBe(200)
  const mobileSession = await connectResponse.json() as { access_token: string }
  expect(mobileSession.access_token).toBeTruthy()
  const mobileBearerOnWeb = await request.get(`${origin}/api/knowledge/items`, {
    headers: { Authorization: `Bearer ${mobileSession.access_token}` }
  })
  expect(mobileBearerOnWeb.status()).toBe(401)

  // Conversely, the web session Cookie cannot stand in for M0's Bearer token.
  const webCookieOnMobileStatus = await page.evaluate(async () => {
    const response = await fetch('/api/mobile/session')
    return response.status
  })
  expect(webCookieOnMobileStatus).toBe(401)

  // Disconnecting the native M0 credential does not revoke the independent
  // browser Cookie session.
  const mobileDisconnect = await request.post(`${origin}/api/mobile/disconnect`, {
    headers: { Authorization: `Bearer ${mobileSession.access_token}` }
  })
  expect(mobileDisconnect.status()).toBe(200)
  const webCookieAfterMobileDisconnect = await page.evaluate(async () => {
    const response = await fetch('/api/knowledge/items')
    return response.status
  })
  expect(webCookieAfterMobileDisconnect).toBe(200)

  // Obtain a second valid M0 session to prove that later browser logout does
  // not revoke the native credential either.
  const reconnectResponse = await request.post(`${origin}/api/mobile/connect`, {
    data: { password: QA_PASSWORD }
  })
  expect(reconnectResponse.status()).toBe(200)
  const reconnectSession = await reconnectResponse.json() as { access_token: string }
  expect(reconnectSession.access_token).toBeTruthy()

  await page.getByRole('link', { name: '知识收件箱', exact: true }).click()
  await expect(page).toHaveURL(`${origin}/knowledge`)
  await expect(page.getByRole('heading', { name: '知识收件箱' })).toBeVisible()
  await page.getByRole('tab', { name: '上传截图' }).click()

  const activeTab = page.locator('.ant-tabs-tabpane-active')
  await activeTab.getByLabel('城市提示（可选）').fill('M5真实HTTP上传')
  await page.locator('input[type="file"]').setInputFiles({
    name: 'm5-real-http.png',
    mimeType: 'image/png',
    buffer: QA_IMAGE
  })

  // setInputFiles exercises a normal webpage multipart form. It does not
  // claim the Android photo picker or Custom Tabs/SFSafari file chooser ran.
  const uploadResponsePromise = page.waitForResponse(response => {
    const url = new URL(response.url())
    return response.request().method() === 'POST' && url.pathname === '/api/knowledge/items/images'
  })
  const uploadRequestPromise = page.waitForRequest(browserRequest => {
    const url = new URL(browserRequest.url())
    return browserRequest.method() === 'POST' && url.pathname === '/api/knowledge/items/images'
  })
  await activeTab.getByRole('button', { name: '压缩、保存并开始处理' }).click()
  const uploadRequest = await uploadRequestPromise
  const uploadResponse = await uploadResponsePromise
  expect(uploadRequest.url()).toBe(`${origin}/api/knowledge/items/images`)
  expect(uploadRequest.headers()['content-type']).toContain('multipart/form-data')
  expect(uploadResponse.status()).toBe(202)
  expect(uploadRequests).toEqual([`POST ${origin}/api/knowledge/items/images`])

  await expect(page).toHaveURL(/\/knowledge\/[0-9a-f-]+$/i)
  const itemId = page.url().split('/').at(-1)!
  await expect(page.getByRole('heading', { name: 'M5真实HTTP上传' })).toBeVisible()
  await expect(page.getByText(/ocr · queued/)).toBeVisible()
  const assetImage = page.getByRole('img', { name: '原始截图 1' })
  await expect(assetImage).toBeVisible()
  await expect.poll(() => assetImage.evaluate(image => (image as HTMLImageElement).naturalWidth)).toBe(2)

  // This helper reads the actual isolated SQLite rows and private asset bytes,
  // not a client-side estimate or an API route mock.
  const stateResponse = await request.get(`${origin}/__fixture/state`)
  expect(stateResponse.status()).toBe(200)
  const state = await stateResponse.json() as M5FixtureState
  expect(state.items).toEqual([{
    id: itemId,
    input_type: 'images',
    status: 'received',
    city_hint: 'M5真实HTTP上传'
  }])
  expect(state.assets).toHaveLength(1)
  expect(state.assets[0]).toMatchObject({
    item_id: itemId,
    sequence_no: 0,
    sha256: QA_IMAGE_SHA256,
    actual_sha256: QA_IMAGE_SHA256,
    byte_size: QA_IMAGE.byteLength,
    actual_byte_size: QA_IMAGE.byteLength,
    mime_type: 'image/png'
  })
  expect(state.jobs).toHaveLength(1)
  expect(state.jobs[0]).toMatchObject({
    item_id: itemId,
    job_type: 'ocr',
    status: 'queued',
    attempt_count: 0
  })
  expect(state).toMatchObject({
    integrity_check: 'ok',
    foreign_key_violations: [],
    worker_background_started: false,
    fake_provider_requests: 0
  })

  // Logout revokes only the web Cookie session. A subsequent protected GET is
  // 401, and normal SPA navigation routes back to login before re-auth.
  const logoutResponsePromise = page.waitForResponse(response => {
    const url = new URL(response.url())
    return response.request().method() === 'POST' && url.pathname === '/api/auth/logout'
  })
  await page.getByTestId('logout-web-session').click()
  const logoutResponse = await logoutResponsePromise
  expect(logoutResponse.status()).toBe(200)
  const mobileAfterWebLogout = await request.get(`${origin}/api/mobile/session`, {
    headers: { Authorization: `Bearer ${reconnectSession.access_token}` }
  })
  expect(mobileAfterWebLogout.status()).toBe(200)
  const protectedAfterLogout = await page.context().request.get(`${origin}/api/knowledge/items`)
  expect(protectedAfterLogout.status()).toBe(401)

  const guardedSessionResponse = page.waitForResponse(response => {
    const url = new URL(response.url())
    return url.pathname === '/api/auth/session' && response.status() === 401
  })
  await page.goto(`${origin}/knowledge`)
  await guardedSessionResponse
  await expect(page).toHaveURL(/\/login(?:\?|$)/)
  const loginLocation = new URL(page.url())
  expect(loginLocation.pathname).toBe('/login')
  expect(loginLocation.searchParams.get('redirect')).toBe('/knowledge')
  await expect(page.getByRole('heading', { name: '访问旅行助手' })).toBeVisible()

  const secondLoginResponsePromise = page.waitForResponse(response => {
    const url = new URL(response.url())
    return response.request().method() === 'POST' && url.pathname === '/api/auth/login'
  })
  await page.getByLabel('共享密码').fill(QA_PASSWORD)
  const reLoginButton = page.locator('.login-card form button[type="submit"]')
  await expect(reLoginButton).toHaveCount(1)
  await reLoginButton.click()
  const secondLoginResponse = await secondLoginResponsePromise
  expect(secondLoginResponse.status()).toBe(200)
  await expect(page).toHaveURL(`${origin}/knowledge`)
  await expect(page.getByRole('heading', { name: '知识收件箱' })).toBeVisible()
  await expect(page.getByText('M5真实HTTP上传')).toBeVisible()
  expect((await page.context().request.get(`${origin}/api/auth/session`)).status()).toBe(200)

  const persistedAfterReLogin = await (await request.get(`${origin}/__fixture/state`)).json() as M5FixtureState
  expect(persistedAfterReLogin.items.map(item => item.id)).toEqual([itemId])
  expect(persistedAfterReLogin.assets[0]?.actual_sha256).toBe(QA_IMAGE_SHA256)
  expect(persistedAfterReLogin.jobs[0]).toMatchObject({ status: 'queued', attempt_count: 0 })
  expect(persistedAfterReLogin.fake_provider_requests).toBe(0)
})

function makePng(width: number, height: number): Buffer {
  const header = Buffer.alloc(13)
  header.writeUInt32BE(width, 0)
  header.writeUInt32BE(height, 4)
  header[8] = 8
  header[9] = 6
  const raw = Buffer.alloc((width * 4 + 1) * height)
  for (let row = 0; row < height; row += 1) {
    const rowOffset = row * (width * 4 + 1)
    raw[rowOffset] = 0
    for (let column = 0; column < width; column += 1) {
      const pixel = rowOffset + 1 + column * 4
      raw[pixel] = 63
      raw[pixel + 1] = 102
      raw[pixel + 2] = 90
      raw[pixel + 3] = 255
    }
  }
  return Buffer.concat([
    Buffer.from([137, 80, 78, 71, 13, 10, 26, 10]),
    pngChunk('IHDR', header),
    pngChunk('IDAT', deflateSync(raw)),
    pngChunk('IEND', Buffer.alloc(0))
  ])
}

function pngChunk(type: string, data: Buffer): Buffer {
  const name = Buffer.from(type, 'ascii')
  const length = Buffer.alloc(4)
  length.writeUInt32BE(data.byteLength, 0)
  const body = Buffer.concat([name, data])
  const checksum = Buffer.alloc(4)
  checksum.writeUInt32BE(crc32(body), 0)
  return Buffer.concat([length, body, checksum])
}

function crc32(input: Buffer): number {
  let crc = 0xffffffff
  for (const byte of input) {
    crc ^= byte
    for (let bit = 0; bit < 8; bit += 1) {
      crc = (crc >>> 1) ^ ((crc & 1) ? 0xedb88320 : 0)
    }
  }
  return (crc ^ 0xffffffff) >>> 0
}
