import { expect, test } from '@playwright/test'

const computerOrigin = 'http://192.168.1.20:8000'
const serverId = 'a7f19ff0-e5d0-4492-8f75-5afe812cb0b3'
const sharedPassword = 'm5-local-shared-password'
const mobileToken = 'm5-memory-only-token'
const expiresAt = '2099-01-01T00:00:00Z'

test('online workbench operation checks the captured M0 session and exposes only its fixed root URL', async ({ page }) => {
  await page.goto('/mobile')
  const observed = await page.evaluate(async ({ computerOrigin, serverId, sharedPassword, mobileToken, expiresAt }) => {
    const connectionPath: string = '/src/mobile/connection.ts'
    const platformPath: string = '/src/mobile/platform.ts'
    const [connection, platform] = await Promise.all([
      import(connectionPath),
      import(platformPath)
    ])
    const requests: Array<{ url: string; method?: string; authorization?: string; data?: unknown; disableRedirects?: boolean }> = []
    const preferenceWrites: Array<{ key: string; value: string }> = []
    let preferenceValue: string | null = null

    platform.mobilePlatform.isNative = () => true
    platform.mobilePlatform.request = async options => {
      requests.push({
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
    platform.mobilePlatform.preferences.get = async () => ({ value: preferenceValue })
    platform.mobilePlatform.preferences.set = async ({ key, value }) => {
      preferenceWrites.push({ key, value })
      preferenceValue = value
    }
    platform.mobilePlatform.preferences.remove = async () => { preferenceValue = null }

    await connection.connectToComputer(computerOrigin, sharedPassword)
    const launchedUrls: string[] = []
    await connection.withOnlineWorkbench(async (url: string) => { launchedUrls.push(url) })

    return { requests, preferenceWrites, launchedUrls }
  }, { computerOrigin, serverId, sharedPassword, mobileToken, expiresAt })

  expect(observed.requests.map(request => request.url)).toEqual([
    `${computerOrigin}/api/mobile/connect`,
    `${computerOrigin}/api/mobile/session`
  ])
  expect(observed.requests[0]).toMatchObject({ method: 'POST', data: { password: sharedPassword }, disableRedirects: true })
  expect(observed.requests[0]?.authorization).toBeUndefined()
  expect(observed.requests[1]).toMatchObject({ method: 'GET', authorization: `Bearer ${mobileToken}`, disableRedirects: true })
  expect(observed.launchedUrls).toEqual([`${computerOrigin}/`])
  expect(new URL(observed.launchedUrls[0]!).search).toBe('')
  expect(new URL(observed.launchedUrls[0]!).hash).toBe('')
  expect(observed.launchedUrls[0]).not.toContain(mobileToken)
  expect(observed.launchedUrls[0]).not.toContain(sharedPassword)

  const durableSettings = JSON.parse(observed.preferenceWrites[0]!.value) as Record<string, unknown>
  expect(Object.keys(durableSettings).sort()).toEqual(['connected_at', 'schema_version', 'server_id', 'server_origin'])
  expect(JSON.stringify(observed.preferenceWrites)).not.toContain(mobileToken)
  expect(JSON.stringify(observed.preferenceWrites)).not.toContain(sharedPassword)
})

test('duplicate, forgotten, redirected, and timed-out online preflights never launch a stale target', async ({ page }) => {
  await page.goto('/mobile')
  const observed = await page.evaluate(async ({ computerOrigin, serverId, sharedPassword, mobileToken, expiresAt }) => {
    const connectionPath: string = '/src/mobile/connection.ts'
    const platformPath: string = '/src/mobile/platform.ts'
    const [connection, platform] = await Promise.all([
      import(connectionPath),
      import(platformPath)
    ])
    let preferenceValue: string | null = null
    let requestUrl = ''
    let timeoutOptions: { connectTimeout?: number; readTimeout?: number; disableRedirects?: boolean } | null = null
    let resolveDeferred: ((response: { url: string; status: number; data: unknown; headers: Record<string, string> }) => void) | undefined
    let sessionStartedResolve: (() => void) | undefined
    const sessionStarted = new Promise<void>(resolve => { sessionStartedResolve = resolve })
    let deferSession = false
    const launched: string[] = []

    platform.mobilePlatform.isNative = () => true
    platform.mobilePlatform.request = async options => {
      requestUrl = options.url
      if (options.url.endsWith('/api/mobile/connect')) {
        return { url: options.url, status: 200, data: { server_id: serverId, protocol_version: 1, access_token: mobileToken, expires_at: expiresAt }, headers: {} }
      }
      if (deferSession) {
        sessionStartedResolve?.()
        return await new Promise(resolve => { resolveDeferred = resolve })
      }
      if (requestUrl.startsWith(computerOrigin)) {
        return { url: requestUrl, status: 200, data: { server_id: serverId, protocol_version: 1, expires_at: expiresAt }, headers: {} }
      }
      throw new Error('unexpected request')
    }
    platform.mobilePlatform.preferences.get = async () => ({ value: preferenceValue })
    platform.mobilePlatform.preferences.set = async ({ value }) => { preferenceValue = value }
    platform.mobilePlatform.preferences.remove = async () => { preferenceValue = null }
    await connection.connectToComputer(computerOrigin, sharedPassword)

    deferSession = true
    const staleOpen = connection.withOnlineWorkbench(async (url: string) => { launched.push(url) })
    await sessionStarted
    const duplicateCode = await connection.withOnlineWorkbench(async (url: string) => { launched.push(url) })
      .then(() => 'unexpected_success')
      .catch((error: { code?: string }) => error.code || 'unknown')
    await connection.forgetComputer()
    resolveDeferred?.({ url: requestUrl, status: 200, data: { server_id: serverId, protocol_version: 1, expires_at: expiresAt }, headers: {} })
    const staleCode = await staleOpen.then(() => 'unexpected_success').catch((error: { code?: string }) => error.code || 'unknown')
    const afterForgetCode = await connection.withOnlineWorkbench(async (url: string) => { launched.push(url) })
      .then(() => 'unexpected_success')
      .catch((error: { code?: string }) => error.code || 'unknown')

    await connection.connectToComputer(computerOrigin, sharedPassword)
    platform.mobilePlatform.request = async options => {
      if (options.url.endsWith('/api/mobile/connect')) {
        return { url: options.url, status: 200, data: { server_id: serverId, protocol_version: 1, access_token: mobileToken, expires_at: expiresAt }, headers: {} }
      }
      return { url: 'http://192.168.1.99:8000/api/mobile/session', status: 200, data: { server_id: serverId, protocol_version: 1, expires_at: expiresAt }, headers: {} }
    }
    const redirectedCode = await connection.withOnlineWorkbench(async (url: string) => { launched.push(url) })
      .then(() => 'unexpected_success')
      .catch((error: { code?: string }) => error.code || 'unknown')

    platform.mobilePlatform.request = async options => {
      if (options.url.endsWith('/api/mobile/connect')) {
        return { url: options.url, status: 200, data: { server_id: serverId, protocol_version: 1, access_token: mobileToken, expires_at: expiresAt }, headers: {} }
      }
      return { url: options.url, status: 200, data: { server_id: 'b7f19ff0-e5d0-4492-8f75-5afe812cb0b3', protocol_version: 1, expires_at: expiresAt }, headers: {} }
    }
    await connection.connectToComputer(computerOrigin, sharedPassword)
    const identityMismatchCode = await connection.withOnlineWorkbench(async (url: string) => { launched.push(url) })
      .then(() => 'unexpected_success')
      .catch((error: { code?: string }) => error.code || 'unknown')
    const afterIdentityMismatchCode = await connection.withOnlineWorkbench(async (url: string) => { launched.push(url) })
      .then(() => 'unexpected_success')
      .catch((error: { code?: string }) => error.code || 'unknown')

    const originalDateNow = Date.now
    Date.now = () => new Date('2026-01-01T00:00:00Z').getTime()
    platform.mobilePlatform.request = async options => {
      if (options.url.endsWith('/api/mobile/connect')) {
        return { url: options.url, status: 200, data: { server_id: serverId, protocol_version: 1, access_token: mobileToken, expires_at: '2026-01-02T00:00:00Z' }, headers: {} }
      }
      return { url: options.url, status: 200, data: { server_id: serverId, protocol_version: 1, expires_at: '2026-01-02T00:00:00Z' }, headers: {} }
    }
    await connection.connectToComputer(computerOrigin, sharedPassword)
    Date.now = () => new Date('2026-01-03T00:00:00Z').getTime()
    const expiredCode = await connection.withOnlineWorkbench(async (url: string) => { launched.push(url) })
      .then(() => 'unexpected_success')
      .catch((error: { code?: string }) => error.code || 'unknown')
    const afterExpiredCode = await connection.withOnlineWorkbench(async (url: string) => { launched.push(url) })
      .then(() => 'unexpected_success')
      .catch((error: { code?: string }) => error.code || 'unknown')
    Date.now = originalDateNow

    platform.mobilePlatform.request = async options => {
      if (options.url.endsWith('/api/mobile/connect')) {
        return { url: options.url, status: 200, data: { server_id: serverId, protocol_version: 1, access_token: mobileToken, expires_at: expiresAt }, headers: {} }
      }
      timeoutOptions = { connectTimeout: options.connectTimeout, readTimeout: options.readTimeout, disableRedirects: options.disableRedirects }
      throw new Error('simulated preflight timeout')
    }
    await connection.connectToComputer(computerOrigin, sharedPassword)
    const timeout = await connection.withOnlineWorkbench(async (url: string) => { launched.push(url) })
      .then(() => ({ code: 'unexpected_success', message: '' }))
      .catch((error: { code?: string; message?: string }) => ({ code: error.code || 'unknown', message: error.message || '' }))

    return { duplicateCode, staleCode, afterForgetCode, redirectedCode, identityMismatchCode, afterIdentityMismatchCode, expiredCode, afterExpiredCode, timeout, timeoutOptions, launched }
  }, { computerOrigin, serverId, sharedPassword, mobileToken, expiresAt })

  expect(observed.duplicateCode).toBe('mobile_operation_in_progress')
  expect(observed.staleCode).toBe('mobile_operation_superseded')
  expect(observed.afterForgetCode).toBe('mobile_reauth_required')
  expect(observed.redirectedCode).toBe('mobile_response_origin_mismatch')
  expect(observed.identityMismatchCode).toBe('mobile_server_mismatch')
  expect(observed.afterIdentityMismatchCode).toBe('mobile_reauth_required')
  expect(observed.expiredCode).toBe('mobile_session_invalid')
  expect(observed.afterExpiredCode).toBe('mobile_reauth_required')
  expect(observed.timeout).toEqual({ code: 'unknown', message: '无法连接电脑。请检查地址、网络和电脑端服务。' })
  expect(observed.timeoutOptions).toEqual({ connectTimeout: 10000, readTimeout: 10000, disableRedirects: true })
  expect(observed.launched).toEqual([])
})

test('Browser adapter has no web fallback, cleans its listener on open failure, and does not wait for finished to unlock retry', async ({ page }) => {
  await page.goto('/mobile')
  const observed = await page.evaluate(async ({ computerOrigin, serverId, sharedPassword, mobileToken, expiresAt }) => {
    const connectionPath: string = '/src/mobile/connection.ts'
    const platformPath: string = '/src/mobile/platform.ts'
    const browserPath: string = '/src/mobile/online-workbench-browser.ts'
    const [connection, platform, browser] = await Promise.all([
      import(connectionPath),
      import(platformPath),
      import(browserPath)
    ])
    const requests: Array<{ url: string; authorization?: string }> = []
    const urls: string[] = []
    let preferenceValue: string | null = null
    let openAttempts = 0
    let listenerRemovals = 0
    let finishedListener: (() => void) | null = null
    let native = false
    const adapter = {
      isNative: () => native,
      open: async (url: string) => {
        openAttempts += 1
        urls.push(url)
        if (openAttempts === 1) throw new Error('private native detail must not escape')
      },
      addFinishedListener: async (listener: () => void) => {
        finishedListener = listener
        return { remove: async () => { listenerRemovals += 1 } }
      }
    }
    const browserService = browser.createOnlineWorkbenchBrowserService(connection.withOnlineWorkbench, adapter)

    platform.mobilePlatform.isNative = () => true
    platform.mobilePlatform.request = async options => {
      requests.push({ url: options.url, authorization: options.headers?.Authorization })
      const data = options.url.endsWith('/api/mobile/connect')
        ? { server_id: serverId, protocol_version: 1, access_token: mobileToken, expires_at: expiresAt }
        : { server_id: serverId, protocol_version: 1, expires_at: expiresAt }
      return { url: options.url, status: 200, data, headers: {} }
    }
    platform.mobilePlatform.preferences.get = async () => ({ value: preferenceValue })
    platform.mobilePlatform.preferences.set = async ({ value }) => { preferenceValue = value }
    platform.mobilePlatform.preferences.remove = async () => { preferenceValue = null }
    const webUnsupported = await browserService.openOnlineWorkbench().then(() => 'unexpected_success').catch((error: { code?: string }) => error.code || 'unknown')
    const callsBeforeNative = requests.length
    native = true
    await connection.connectToComputer(computerOrigin, sharedPassword)
    const activeAfterConnect = connection.hasActiveMobileSession()
    const openFailure = await browserService.openOnlineWorkbench().then(() => ({ code: 'unexpected_success', message: '' })).catch((error: { code?: string; message?: string }) => ({ code: error.code || 'unknown', message: error.message || '' }))
    const openSuccess = await browserService.openOnlineWorkbench().then(() => 'success').catch((error: { code?: string }) => `failed:${error.code || 'unknown'}`)
    const settledWithoutFinishedEvent = urls.length === 2
    const thirdOpen = await browserService.openOnlineWorkbench().then(() => 'success').catch((error: { code?: string }) => `failed:${error.code || 'unknown'}`)
    const requestsAfterRetries = requests.length
    finishedListener?.()

    return { webUnsupported, callsBeforeNative, requests, urls, activeAfterConnect, openFailure, openSuccess, thirdOpen, settledWithoutFinishedEvent, requestsAfterRetries, listenerRemovals }
  }, { computerOrigin, serverId, sharedPassword, mobileToken, expiresAt })

  expect(observed.webUnsupported).toBe('online_workbench_native_required')
  expect(observed.callsBeforeNative).toBe(0)
  expect(observed.activeAfterConnect).toBe(true)
  expect(observed.openFailure).toEqual({ code: 'online_workbench_open_failed', message: '系统浏览器未能打开在线工作台，请稍后重试。' })
  expect(observed.openSuccess).toBe('success')
  expect(observed.thirdOpen).toBe('success')
  expect(observed.urls).toEqual([`${computerOrigin}/`, `${computerOrigin}/`, `${computerOrigin}/`])
  expect(observed.settledWithoutFinishedEvent).toBe(true)
  expect(observed.requestsAfterRetries).toBe(4)
  expect(observed.listenerRemovals).toBeGreaterThanOrEqual(2)
  expect(JSON.stringify(observed.urls)).not.toContain(mobileToken)
  expect(JSON.stringify(observed.urls)).not.toContain(sharedPassword)
  expect(observed.requests.filter(request => request.url.endsWith('/api/mobile/session')).every(request => request.authorization === `Bearer ${mobileToken}`)).toBe(true)
})

test('forget during Browser listener setup cancels the launch and removes the late listener', async ({ page }) => {
  await page.goto('/mobile')
  const observed = await page.evaluate(async ({ computerOrigin, serverId, sharedPassword, mobileToken, expiresAt }) => {
    const connectionPath: string = '/src/mobile/connection.ts'
    const platformPath: string = '/src/mobile/platform.ts'
    const browserPath: string = '/src/mobile/online-workbench-browser.ts'
    const [connection, platform, browser] = await Promise.all([
      import(connectionPath),
      import(platformPath),
      import(browserPath)
    ])
    let preferenceValue: string | null = null
    let listenerStartResolve: (() => void) | undefined
    const listenerStarted = new Promise<void>(resolve => { listenerStartResolve = resolve })
    let resolveListener: ((listener: { remove(): Promise<void> }) => void) | undefined
    let opens = 0
    let removals = 0
    const adapter = {
      isNative: () => true,
      open: async (_url: string) => { opens += 1 },
      addFinishedListener: async (_finished: () => void) => {
        listenerStartResolve?.()
        return await new Promise<{ remove(): Promise<void> }>(resolve => { resolveListener = resolve })
      }
    }
    const service = browser.createOnlineWorkbenchBrowserService(connection.withOnlineWorkbench, adapter)
    platform.mobilePlatform.isNative = () => true
    platform.mobilePlatform.request = async options => {
      const data = options.url.endsWith('/api/mobile/connect')
        ? { server_id: serverId, protocol_version: 1, access_token: mobileToken, expires_at: expiresAt }
        : { server_id: serverId, protocol_version: 1, expires_at: expiresAt }
      return { url: options.url, status: 200, data, headers: {} }
    }
    platform.mobilePlatform.preferences.get = async () => ({ value: preferenceValue })
    platform.mobilePlatform.preferences.set = async ({ value }) => { preferenceValue = value }
    platform.mobilePlatform.preferences.remove = async () => { preferenceValue = null }
    await connection.connectToComputer(computerOrigin, sharedPassword)

    const opening = service.openOnlineWorkbench().then(() => 'unexpected_success').catch((error: { code?: string }) => error.code || 'unknown')
    await listenerStarted
    await connection.forgetComputer()
    resolveListener?.({ remove: async () => { removals += 1 } })
    const openCode = await opening
    const afterForgetCode = await service.openOnlineWorkbench().then(() => 'unexpected_success').catch((error: { code?: string }) => error.code || 'unknown')
    return { openCode, afterForgetCode, opens, removals }
  }, { computerOrigin, serverId, sharedPassword, mobileToken, expiresAt })

  expect(observed.openCode).toBe('mobile_operation_superseded')
  expect(observed.afterForgetCode).toBe('mobile_reauth_required')
  expect(observed.opens).toBe(0)
  expect(observed.removals).toBe(1)
})
