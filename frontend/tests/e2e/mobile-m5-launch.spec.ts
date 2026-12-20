import { expect, test } from '@playwright/test'
import type { HttpOptions } from '@capacitor/core'

const computerOrigin = 'http://192.168.1.20:8000'
const editedOrigin = 'http://192.168.1.99:9000'
const serverId = 'a7f19ff0-e5d0-4492-8f75-5afe812cb0b3'
const sharedPassword = 'm5-local-shared-password'
const mobileToken = 'm5-memory-only-token'
const expiresAt = '2099-01-01T00:00:00Z'

test('real MobileHome click opens only the captured computer root and recovers from Browser errors without waiting for finished', async ({ page }, testInfo) => {
  const networkApiRequests: string[] = []
  page.on('request', request => {
    const pathname = new URL(request.url()).pathname
    if (pathname.startsWith('/api/') || pathname === '/health') networkApiRequests.push(`${request.method()} ${pathname}`)
  })
  await page.route('**/api/**', route => route.abort())
  await page.route('**/health', route => route.abort())
  await page.setViewportSize({ width: 390, height: 844 })
  await page.goto('/mobile')
  await expect(page.getByTestId('open-online-workbench')).toBeDisabled()
  await expect.poll(() => networkApiRequests).toEqual([])
  await page.screenshot({ path: testInfo.outputPath('mobile-home-390.png'), fullPage: true })

  await page.setViewportSize({ width: 1280, height: 900 })
  await page.screenshot({ path: testInfo.outputPath('mobile-home-1280.png'), fullPage: true })
  await page.setViewportSize({ width: 390, height: 844 })

  await page.evaluate(async ({ computerOrigin, serverId, mobileToken, expiresAt }) => {
    const platformPath: string = '/src/mobile/platform.ts'
    const browserPath: string = '/src/mobile/online-workbench-browser.ts'
    const [platformModule, browserModule] = await Promise.all([
      import(platformPath),
      import(browserPath)
    ])
    const observation = {
      nativeRequests: [] as Array<{ url: string; method?: string; authorization?: string; data?: unknown; disableRedirects?: boolean }>,
      preferenceWrites: [] as Array<{ key: string; value: string }>,
      openUrls: [] as string[],
      listenerRegistrations: 0,
      listenerRemovals: 0,
      openAttempts: 0,
      finishedListener: null as (() => void) | null,
      preferenceValues: new Map<string, string>()
    }

    platformModule.mobilePlatform.isNative = () => true
    platformModule.mobilePlatform.request = async (options: HttpOptions) => {
      observation.nativeRequests.push({
        url: options.url,
        method: options.method,
        authorization: options.headers?.Authorization,
        data: options.data,
        disableRedirects: options.disableRedirects
      })
      const data = options.url.endsWith('/api/mobile/connect')
        ? { server_id: serverId, protocol_version: 1, access_token: mobileToken, expires_at: expiresAt }
        : { server_id: serverId, protocol_version: 1, expires_at: expiresAt }
      return { url: options.url, status: 200, data, headers: {} }
    }
    platformModule.mobilePlatform.preferences.get = async ({ key }: { key: string }) => ({ value: observation.preferenceValues.get(key) ?? null })
    platformModule.mobilePlatform.preferences.set = async ({ key, value }: { key: string; value: string }) => {
      observation.preferenceWrites.push({ key, value })
      observation.preferenceValues.set(key, value)
    }
    platformModule.mobilePlatform.preferences.remove = async ({ key }: { key: string }) => { observation.preferenceValues.delete(key) }

    const browserSeam = browserModule.workbenchBrowser as typeof browserModule.workbenchBrowser & { __m5LaunchObservation?: typeof observation }
    browserSeam.isNative = () => true
    browserSeam.open = async (url: string) => {
      observation.openAttempts += 1
      observation.openUrls.push(url)
      if (observation.openAttempts === 1) throw new Error('private Browser failure detail')
    }
    browserSeam.addFinishedListener = async (listener: () => void) => {
      observation.listenerRegistrations += 1
      observation.finishedListener = listener
      return { remove: async () => { observation.listenerRemovals += 1 } }
    }
    Object.defineProperty(browserSeam, '__m5LaunchObservation', { value: observation, configurable: true })
  }, { computerOrigin, serverId, mobileToken, expiresAt })

  await page.getByLabel('电脑地址').fill(computerOrigin)
  await page.getByLabel('电脑端共享密码').fill(sharedPassword)
  await page.getByRole('button', { name: '连接电脑', exact: true }).click()
  await expect(page.getByTestId('connection-state')).toHaveText('已连接')
  await expect(page.getByLabel('电脑端共享密码')).toHaveValue('')
  await expect(page.getByTestId('open-online-workbench')).toBeEnabled()

  // Editing the visible field after pairing must not redirect the online action.
  await page.getByLabel('电脑地址').fill(editedOrigin)
  const openButton = page.getByTestId('open-online-workbench')
  const workbenchStatus = page.locator('section[aria-labelledby="online-workbench-title"] [role="status"]')

  await openButton.click()
  await expect(workbenchStatus).toContainText('系统浏览器未能打开在线工作台')
  await expect(workbenchStatus).not.toContainText('private Browser failure detail')
  await expect(openButton).toBeEnabled()

  await openButton.click()
  await expect(workbenchStatus).toContainText('已发起打开工作台')
  await expect(openButton).toBeEnabled()
  // No finished callback is fired here. A missing close notification must not lock retry.
  await openButton.click()
  await expect(workbenchStatus).toContainText('已发起打开工作台')
  await expect(openButton).toBeEnabled()

  const beforeFinished = await page.evaluate(async () => {
    const browserPath: string = '/src/mobile/online-workbench-browser.ts'
    const browserModule = await import(browserPath)
    const browserSeam = browserModule.workbenchBrowser as typeof browserModule.workbenchBrowser & {
      __m5LaunchObservation?: { nativeRequests: unknown[]; openUrls: string[]; preferenceWrites: Array<{ key: string; value: string }>; listenerRemovals: number }
    }
    const observation = browserSeam.__m5LaunchObservation!
    return {
      nativeRequests: observation.nativeRequests,
      openUrls: observation.openUrls,
      preferenceWrites: observation.preferenceWrites,
      listenerRemovals: observation.listenerRemovals
    }
  })
  const requestCountBeforeFinished = beforeFinished.nativeRequests.length
  await page.evaluate(async () => {
    const browserPath: string = '/src/mobile/online-workbench-browser.ts'
    const browserModule = await import(browserPath)
    const browserSeam = browserModule.workbenchBrowser as typeof browserModule.workbenchBrowser & {
      __m5LaunchObservation?: { finishedListener: (() => void) | null }
    }
    browserSeam.__m5LaunchObservation?.finishedListener?.()
  })
  await expect(workbenchStatus).toContainText('本机行程和资料仍保留，新行程可通过“查看电脑行程”保存')
  await expect.poll(async () => {
    const latest = await page.evaluate(async () => {
      const browserPath: string = '/src/mobile/online-workbench-browser.ts'
      const browserModule = await import(browserPath)
      const browserSeam = browserModule.workbenchBrowser as typeof browserModule.workbenchBrowser & {
        __m5LaunchObservation?: { nativeRequests: unknown[] }
      }
      return browserSeam.__m5LaunchObservation!.nativeRequests.length
    })
    return latest
  }).toBe(requestCountBeforeFinished)

  const observed = await page.evaluate(async () => {
    const browserPath: string = '/src/mobile/online-workbench-browser.ts'
    const browserModule = await import(browserPath)
    const browserSeam = browserModule.workbenchBrowser as typeof browserModule.workbenchBrowser & {
      __m5LaunchObservation?: { nativeRequests: Array<{ url: string; method?: string; authorization?: string; data?: unknown; disableRedirects?: boolean }>; openUrls: string[]; preferenceWrites: Array<{ key: string; value: string }>; listenerRegistrations: number; listenerRemovals: number }
    }
    return browserSeam.__m5LaunchObservation!
  })
  expect(observed.nativeRequests.map((request: { url: string }) => request.url)).toEqual([
    `${computerOrigin}/api/mobile/connect`,
    `${computerOrigin}/api/mobile/session`,
    `${computerOrigin}/api/mobile/session`,
    `${computerOrigin}/api/mobile/session`
  ])
  expect(observed.nativeRequests[0]).toMatchObject({ method: 'POST', data: { password: sharedPassword }, disableRedirects: true })
  expect(observed.nativeRequests[0]?.authorization).toBeUndefined()
  expect(observed.nativeRequests.slice(1).every((request: { authorization?: string; disableRedirects?: boolean }) => request.authorization === `Bearer ${mobileToken}` && request.disableRedirects === true)).toBe(true)
  expect(observed.openUrls).toEqual([`${computerOrigin}/`, `${computerOrigin}/`, `${computerOrigin}/`])
  for (const url of observed.openUrls) {
    const parsed = new URL(url)
    expect(parsed.origin).toBe(computerOrigin)
    expect(parsed.pathname).toBe('/')
    expect(parsed.search).toBe('')
    expect(parsed.hash).toBe('')
    expect(url).not.toContain(sharedPassword)
    expect(url).not.toContain(mobileToken)
  }
  expect(observed.preferenceWrites).toHaveLength(1)
  expect(Object.keys(JSON.parse(observed.preferenceWrites[0]!.value) as Record<string, unknown>).sort())
    .toEqual(['connected_at', 'schema_version', 'server_id', 'server_origin'])
  expect(JSON.stringify(observed.preferenceWrites)).not.toContain(sharedPassword)
  expect(JSON.stringify(observed.preferenceWrites)).not.toContain(mobileToken)
  expect(observed.listenerRegistrations).toBe(3)
  expect(observed.listenerRemovals).toBeGreaterThanOrEqual(3)
  expect(networkApiRequests).toEqual([])
})
