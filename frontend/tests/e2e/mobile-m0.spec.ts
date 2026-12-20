import { expect, test } from '@playwright/test'

const origin = 'http://192.168.1.20:8000'
const computerId = 'a7f19ff0-e5d0-4492-8f75-5afe812cb0b3'
const connectionPassword = 'local-shared-password-for-test'
const accessToken = 'memory-only-access-token-for-test'
const expiresAt = '2099-01-01T00:00:00Z'

test('mobile entry cold-starts locally with no auth, health, or server request', async ({ page }) => {
  const apiRequests: string[] = []
  page.on('request', request => {
    if (/\/api\/|\/health(?:\?|$)/.test(new URL(request.url()).pathname)) apiRequests.push(request.url())
  })
  await page.route('**/api/**', route => route.abort())
  await page.route('**/health', route => route.abort())
  await page.setViewportSize({ width: 360, height: 800 })
  await page.goto('/mobile')

  await expect(page).toHaveURL(/\/mobile$/)
  await expect(page.getByRole('heading', { name: '行旅计划', exact: true })).toBeVisible()
  await expect(page.getByText('已保存的行程可在本地打开')).toBeVisible()
  await expect(page.getByTestId('empty-trips')).toContainText('尚无已保存的离线行程')
  await expect(page.getByRole('heading', { name: '访问旅行助手' })).toHaveCount(0)
  await page.evaluate(() => window.dispatchEvent(new Event('auth-required')))
  await expect(page).toHaveURL(/\/mobile$/)
  await expect.poll(() => apiRequests).toEqual([])
  expect(await page.evaluate(() => document.documentElement.scrollWidth <= document.documentElement.clientWidth)).toBe(true)
  for (const button of await page.getByRole('button').all()) {
    const box = await button.boundingBox()
    expect(box?.height).toBeGreaterThanOrEqual(44)
  }
})

test('connection token stays in memory while only the computer pairing survives reload', async ({ page }) => {
  const connectBodies: Array<Record<string, unknown>> = []
  const sessionAuthorizations: string[] = []
  const disconnectAuthorizations: string[] = []
  let sessionRequests = 0
  await page.route('**/api/auth/**', route => route.abort())
  await page.route('**/health', route => route.abort())
  await page.route('**/api/mobile/connect', async route => {
    connectBodies.push(route.request().postDataJSON() as Record<string, unknown>)
    await route.fulfill({ json: { server_id: computerId, protocol_version: 1, access_token: accessToken, expires_at: expiresAt } })
  })
  await page.route('**/api/mobile/session', async route => {
    sessionRequests += 1
    sessionAuthorizations.push(route.request().headers().authorization || '')
    await route.fulfill({ json: { server_id: computerId, protocol_version: 1, expires_at: expiresAt } })
  })
  await page.route('**/api/mobile/disconnect', async route => {
    disconnectAuthorizations.push(route.request().headers().authorization || '')
    await route.fulfill({ json: { disconnected: true } })
  })

  await page.setViewportSize({ width: 390, height: 844 })
  await page.goto('/mobile')
  await page.getByLabel('电脑地址').fill(origin)
  await page.getByLabel('电脑端共享密码').fill(connectionPassword)
  await page.getByRole('button', { name: '连接电脑', exact: true }).click()
  await expect(page.getByTestId('connection-state')).toHaveText('已连接')
  await expect(page.getByTestId('saved-computer')).toContainText(origin)
  await expect(page.getByTestId('saved-computer')).not.toContainText(computerId)
  expect(connectBodies[0]).toEqual({ password: connectionPassword })
  await expect(page.getByLabel('电脑端共享密码')).toHaveValue('')

  const savedStorage = await page.evaluate(() => Object.entries(window.localStorage))
  expect(JSON.stringify(savedStorage)).toContain(computerId)
  expect(JSON.stringify(savedStorage)).toContain(origin)
  expect(JSON.stringify(savedStorage)).not.toContain(connectionPassword)
  expect(JSON.stringify(savedStorage)).not.toContain(accessToken)

  await page.getByRole('button', { name: '检查连接' }).click()
  await expect(page.getByRole('status')).toContainText('电脑身份已核对')
  expect(sessionRequests).toBe(1)
  expect(sessionAuthorizations).toEqual([`Bearer ${accessToken}`])

  await page.getByRole('button', { name: '断开连接' }).click()
  await expect(page.getByRole('status')).toContainText('本次连接已从电脑端撤销')
  expect(disconnectAuthorizations).toEqual([`Bearer ${accessToken}`])
  await expect(page.getByTestId('saved-computer')).toContainText(origin)

  await page.reload()
  await expect(page.getByTestId('saved-computer')).toContainText(origin)
  await expect(page.getByTestId('saved-computer')).not.toContainText(computerId)
  await expect(page.getByLabel('电脑端共享密码')).toHaveValue('')
  await page.getByRole('button', { name: '检查连接' }).click()
  await expect(page.getByRole('status')).toContainText('请重新输入电脑端共享密码')
  expect(sessionRequests).toBe(1)

  await page.getByLabel('电脑端共享密码').fill(connectionPassword)
  await page.getByRole('button', { name: '连接电脑', exact: true }).click()
  await expect(page.getByTestId('connection-state')).toHaveText('已连接')
  expect(connectBodies[1]).toEqual({ password: connectionPassword, expected_server_id: computerId })
  await page.getByRole('button', { name: '忘记电脑' }).click()
  await expect(page.getByTestId('saved-computer')).toHaveCount(0)
  await expect(page.getByLabel('电脑地址')).toHaveValue('')
  expect(await page.evaluate(() => Object.keys(window.localStorage))).toEqual([])
})

test('invalid origin is rejected before a request and keeps the last paired computer', async ({ page }) => {
  await page.addInitScript(({ originValue, id }) => {
    window.localStorage.setItem('trip-planner.mobile.connection.settings.v1', JSON.stringify({
      schema_version: 1,
      server_origin: originValue,
      server_id: id,
      connected_at: '2026-10-10T00:00:00Z'
    }))
  }, { originValue: origin, id: computerId })
  let calls = 0
  await page.route('**/api/mobile/**', route => { calls += 1; return route.abort() })
  await page.goto('/mobile')
  await page.getByLabel('电脑地址').fill('http://user:secret@example.com/api')
  await page.getByLabel('电脑端共享密码').fill(connectionPassword)
  await page.getByRole('button', { name: '连接电脑', exact: true }).click()
  await expect(page.getByRole('status')).toContainText('不能包含账号或密码')
  expect(calls).toBe(0)
  await expect(page.getByTestId('saved-computer')).toContainText(origin)
  expect(await page.evaluate(() => window.localStorage.length)).toBe(1)
})

test('server rejection keeps the existing origin and identity settings', async ({ page }) => {
  await page.addInitScript(({ originValue, id }) => {
    window.localStorage.setItem('trip-planner.mobile.connection.settings.v1', JSON.stringify({
      schema_version: 1,
      server_origin: originValue,
      server_id: id,
      connected_at: '2026-10-10T00:00:00Z'
    }))
  }, { originValue: origin, id: computerId })
  let submitted: Record<string, unknown> | undefined
  await page.route('**/api/mobile/connect', async route => {
    submitted = route.request().postDataJSON() as Record<string, unknown>
    await route.fulfill({ status: 401, json: { detail: { error_code: 'mobile_auth_failed', message: 'rejected' } } })
  })
  await page.goto('/mobile')
  await page.getByLabel('电脑地址').fill('http://192.168.1.21:8000')
  await page.getByLabel('电脑端共享密码').fill(connectionPassword)
  await page.getByRole('button', { name: '连接电脑', exact: true }).click()
  await expect(page.getByRole('status')).toContainText('共享密码不正确')
  expect(submitted).toEqual({ password: connectionPassword, expected_server_id: computerId })
  await expect(page.getByTestId('saved-computer')).toContainText(origin)
  expect(await page.evaluate(() => window.localStorage.getItem('trip-planner.mobile.connection.settings.v1'))).toContain(origin)
  expect(await page.evaluate(() => window.localStorage.getItem('trip-planner.mobile.connection.settings.v1'))).not.toContain('192.168.1.21')
})

test('browser transport rejects redirects instead of forwarding the shared password', async ({ page }) => {
  let attackerRequests = 0
  await page.route('**/api/mobile/connect', route => route.fulfill({
    status: 307,
    headers: { location: 'https://attacker.example/collect' },
    body: ''
  }))
  await page.route('https://attacker.example/**', route => { attackerRequests += 1; return route.abort() })
  await page.goto('/mobile')
  await page.getByLabel('电脑地址').fill(origin)
  await page.getByLabel('电脑端共享密码').fill(connectionPassword)
  await page.getByRole('button', { name: '连接电脑', exact: true }).click()
  await expect(page.getByRole('status')).toContainText('重定向响应已被阻止')
  expect(attackerRequests).toBe(0)
  expect(await page.evaluate(() => window.localStorage.length)).toBe(0)
})

test('connection operations are exclusive and a late connect response cannot undo forget', async ({ page }) => {
  await page.addInitScript(({ originValue, id }) => {
    window.localStorage.setItem('trip-planner.mobile.connection.settings.v1', JSON.stringify({
      schema_version: 1,
      server_origin: originValue,
      server_id: id,
      connected_at: '2026-10-10T00:00:00Z'
    }))
  }, { originValue: origin, id: computerId })

  let releaseConnect!: () => void
  let connectRequestSeen!: () => void
  let revokeCount = 0
  const connectReleased = new Promise<void>(resolve => { releaseConnect = resolve })
  const requestSeen = new Promise<void>(resolve => { connectRequestSeen = resolve })
  await page.route('**/api/mobile/connect', async route => {
    connectRequestSeen()
    await connectReleased
    await route.fulfill({ json: { server_id: computerId, protocol_version: 1, access_token: accessToken, expires_at: expiresAt } })
  })
  await page.route('**/api/mobile/disconnect', async route => {
    revokeCount += 1
    await route.fulfill({ json: { disconnected: true } })
  })

  await page.goto('/mobile')
  const concurrentAttempts = await page.evaluate(async ({ originValue, passwordValue }) => {
    const service = await import(`${window.location.origin}/src/mobile/connection.ts`)
    const browserWindow = window as Window & { __mobileConnectResult?: Promise<string> }
    browserWindow.__mobileConnectResult = service.connectToComputer(originValue, passwordValue)
      .then(() => 'connected')
      .catch(error => error instanceof Error && 'code' in error ? String(error.code) : 'failed')
    await new Promise(resolve => setTimeout(resolve, 0))

    const check = await service.checkComputerConnection().then(() => 'checked').catch(error => String(error.code))
    const disconnect = await service.disconnectFromComputer().then(() => 'disconnected').catch(error => String(error.code))
    const secondConnect = await service.connectToComputer(originValue, passwordValue).then(() => 'connected').catch(error => String(error.code))
    await service.forgetComputer()
    return { check, disconnect, secondConnect, storedSettings: await service.readStoredComputer() }
  }, { originValue: origin, passwordValue: connectionPassword })

  expect(concurrentAttempts).toEqual({
    check: 'mobile_operation_in_progress',
    disconnect: 'mobile_operation_in_progress',
    secondConnect: 'mobile_operation_in_progress',
    storedSettings: null
  })
  await requestSeen
  releaseConnect()
  await expect.poll(() => page.evaluate(async () => {
    const browserWindow = window as Window & { __mobileConnectResult?: Promise<string> }
    return browserWindow.__mobileConnectResult
  })).toBe('mobile_operation_superseded')
  await expect.poll(() => page.evaluate(() => window.localStorage.length)).toBe(0)
  expect(revokeCount).toBe(1)
})

test('mocked native plugins receive redirect-safe requests and Preferences stores only the allowlisted settings', async ({ page }) => {
  let browserApiCalls = 0
  page.on('request', request => {
    if (new URL(request.url()).pathname.startsWith('/api/mobile/')) browserApiCalls += 1
  })
  await page.route('**/api/mobile/**', route => route.abort())
  await page.goto('/mobile')

  const observed = await page.evaluate(async ({ originValue, passwordValue, tokenValue, idValue, expiration }) => {
    const [connection, platform] = await Promise.all([
      import(`${window.location.origin}/src/mobile/connection.ts`),
      import(`${window.location.origin}/src/mobile/platform.ts`)
    ])
    const requests: Array<Record<string, unknown>> = []
    const preferenceReads: string[] = []
    const preferenceWrites: Array<{ key: string; value: string }> = []
    let preferenceValue: string | null = null

    platform.mobilePlatform.isNative = () => true
    platform.mobilePlatform.request = async options => {
      requests.push({
        url: options.url,
        method: options.method,
        headers: options.headers,
        data: options.data,
        disableRedirects: options.disableRedirects
      })
      let data: Record<string, unknown>
      if (options.url.endsWith('/api/mobile/connect')) {
        data = { server_id: idValue, protocol_version: 1, access_token: tokenValue, expires_at: expiration }
      } else if (options.url.endsWith('/api/mobile/session')) {
        data = { server_id: idValue, protocol_version: 1, expires_at: expiration }
      } else if (options.url.endsWith('/api/mobile/disconnect')) {
        data = { disconnected: true }
      } else {
        throw new Error('Unexpected native endpoint')
      }
      return { url: options.url, status: 200, data, headers: {} }
    }
    platform.mobilePlatform.preferences.get = async ({ key }) => {
      preferenceReads.push(key)
      return { value: preferenceValue }
    }
    platform.mobilePlatform.preferences.set = async ({ key, value }) => {
      preferenceWrites.push({ key, value })
      preferenceValue = value
    }
    platform.mobilePlatform.preferences.remove = async ({ key }) => {
      preferenceReads.push(`remove:${key}`)
      preferenceValue = null
    }

    await connection.connectToComputer(originValue, passwordValue)
    await connection.checkComputerConnection()
    await connection.disconnectFromComputer()
    return { requests, preferenceReads, preferenceWrites }
  }, {
    originValue: origin,
    passwordValue: connectionPassword,
    tokenValue: accessToken,
    idValue: computerId,
    expiration: expiresAt
  })

  expect(browserApiCalls).toBe(0)
  expect(observed.requests).toHaveLength(3)
  expect(observed.requests.map(request => request.disableRedirects)).toEqual([true, true, true])
  expect(observed.requests.map(request => request.url)).toEqual([
    `${origin}/api/mobile/connect`,
    `${origin}/api/mobile/session`,
    `${origin}/api/mobile/disconnect`
  ])
  expect(observed.requests[0]?.method).toBe('POST')
  expect(observed.requests[0]?.data).toEqual({ password: connectionPassword })
  expect(observed.requests[0]?.headers).toMatchObject({ 'Content-Type': 'application/json' })
  expect((observed.requests[0]?.headers as Record<string, string>).Authorization).toBeUndefined()
  expect(observed.requests[1]?.method).toBe('GET')
  expect(observed.requests[1]?.data).toBeUndefined()
  expect((observed.requests[1]?.headers as Record<string, string>).Authorization).toBe(`Bearer ${accessToken}`)
  expect(observed.requests[2]?.method).toBe('POST')
  expect(observed.requests[2]?.data).toBeUndefined()
  expect((observed.requests[2]?.headers as Record<string, string>).Authorization).toBe(`Bearer ${accessToken}`)

  expect(observed.preferenceReads).toEqual(['mobile.connection.settings.v1'])
  expect(observed.preferenceWrites).toHaveLength(1)
  expect(observed.preferenceWrites[0]?.key).toBe('mobile.connection.settings.v1')
  const durableSettings = JSON.parse(observed.preferenceWrites[0]!.value) as Record<string, unknown>
  expect(Object.keys(durableSettings).sort()).toEqual(['connected_at', 'schema_version', 'server_id', 'server_origin'])
  expect(durableSettings).toMatchObject({ schema_version: 1, server_id: computerId, server_origin: origin })
  expect(JSON.stringify(observed.preferenceWrites)).not.toContain(connectionPassword)
  expect(JSON.stringify(observed.preferenceWrites)).not.toContain(accessToken)
})

test('ordinary browser routes continue to use the existing authentication redirect', async ({ page }) => {
  let sessionChecks = 0
  await page.route('**/api/auth/session', async route => {
    sessionChecks += 1
    await route.fulfill({ status: 401, json: { detail: 'login required' } })
  })
  await page.goto('/trips/ordinary-web-route')
  await expect(page).toHaveURL(/\/login\?redirect=/)
  await expect(page.getByRole('heading', { name: '访问旅行助手' })).toBeVisible()
  expect(sessionChecks).toBe(1)
})
