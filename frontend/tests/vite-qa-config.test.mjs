import assert from 'node:assert/strict'
import { readFile } from 'node:fs/promises'
import test from 'node:test'

const qaModule = await import('./vite-qa.config.ts')

function invokeGuard(url) {
  let nextCalled = false
  const response = {
    statusCode: 0,
    headers: {},
    body: '',
    writeHead(statusCode, headers) {
      this.statusCode = statusCode
      this.headers = headers
    },
    end(body) { this.body = body ?? '' },
  }
  qaModule.guardUnmockedApiRequest({ url }, response, () => { nextCalled = true })
  return { nextCalled, response }
}

test('isolated QA Vite binds strict loopback and has no proxy or broad CORS configuration', () => {
  const server = qaModule.default.server
  assert.equal(server.host, '127.0.0.1')
  assert.equal(server.port, 5192)
  assert.equal(server.strictPort, true)
  assert.equal(server.proxy, undefined)
  assert.equal(server.cors, undefined)
  assert.ok(qaModule.default.plugins.some(plugin => plugin.name === 'planning-request-qa-api-guard'))
})

test('isolated QA Vite does not load env files or compile map credentials', async () => {
  assert.equal(qaModule.default.envDir, false)
  assert.equal(qaModule.default.define, undefined)
  const resultSource = await readFile(new URL('../src/views/Result.vue', import.meta.url), 'utf8')
  const mapSource = await readFile(new URL('../src/utils/runtime-map.ts', import.meta.url), 'utf8')
  const apiSource = await readFile(new URL('../src/services/api.ts', import.meta.url), 'utf8')
  const envTypes = await readFile(new URL('../src/vite-env.d.ts', import.meta.url), 'utf8')
  assert.doesNotMatch(`${resultSource}\n${mapSource}\n${apiSource}\n${envTypes}`, /VITE_AMAP/)
  assert.doesNotMatch(`${resultSource}\n${mapSource}\n${apiSource}\n${envTypes}`, /securityJsCode/)
})

test('unmocked health, API, and map proxy paths receive local deterministic 503 without forwarding', () => {
  for (const path of [
    '/health', '/health?probe=1', '/api', '/api/auth/session', '/api/trip/plan-requests',
    '/_AMapService', '/_AMapService/v3/log/init', '/_AMapService/v4/map/styles',
  ]) {
    const { nextCalled, response } = invokeGuard(path)
    assert.equal(nextCalled, false, `${path} must not reach a proxy or Vite fallback`)
    assert.equal(response.statusCode, 503)
    assert.equal(response.headers['Cache-Control'], 'no-store')
    assert.deepEqual(JSON.parse(response.body), {
      detail: { error_code: 'qa_request_blocked', message: '未模拟的QA请求已阻断' },
    })
  }
})

test('non-API routes continue normally and the regular developer proxy remains unchanged', async () => {
  const { nextCalled } = invokeGuard('/src/main.ts')
  assert.equal(nextCalled, true)

  const normalConfig = await readFile(new URL('../vite.config.ts', import.meta.url), 'utf8')
  assert.match(normalConfig, /target:\s*'http:\/\/localhost:8000'/)
  assert.doesNotMatch(normalConfig, /planning-request-qa-api-guard/)

  const sourceE2e = await readFile(new URL('./e2e/planning-request-recovery.spec.ts', import.meta.url), 'utf8')
  assert.match(sourceE2e, /target\.port === '5192'/)
  assert.match(sourceE2e, /route\.abort\('blockedbyclient'\)/)
})

test('source suites launch their own guarded server even with a stale real endpoint', async () => {
  process.env.E2E_BASE_URL = 'http://127.0.0.1:8000'
  for (const path of ['../playwright.config.ts', './planning-request-recovery.playwright.config.ts', './playwright-planning-home.config.ts']) {
    const { default: config } = await import(path)
    assert.equal(config.use.baseURL, 'http://127.0.0.1:5192')
    assert.equal(process.env.E2E_BASE_URL, config.use.baseURL)
    assert.equal(config.testIgnore, '**/*-real.spec.ts')
    assert.equal(config.webServer.reuseExistingServer, false)
    assert.equal(config.webServer.port, 5192)
    assert.match(config.webServer.command, /--config tests\/vite-qa\.config\.ts .*--strictPort/)
    assert.ok(config.use.launchOptions.args.includes('--proxy-bypass-list=<-loopback>;127.0.0.1:5192'))
  }
})

test('real suites require an explicit matching fixture and isolated loopback origins', async () => {
  const { realFixture } = await import('./real-fixture.ts')
  const env = { E2E_REAL_SUITE: 'm4', E2E_BASE_URL: 'http://127.0.0.1:5182' }
  assert.throws(() => realFixture(undefined, {}))
  assert.throws(() => realFixture(undefined, { E2E_BASE_URL: env.E2E_BASE_URL }))
  assert.throws(() => realFixture('mobile', env))
  assert.throws(() => realFixture('mobile', { E2E_REAL_SUITE: 'mobile', E2E_BASE_URL: 'http://127.0.0.1:5173' }))
  for (const url of [
    undefined, 'http://127.0.0.1:8000', 'http://127.0.0.1:80', 'http://127.0.0.1:65536',
    'http://127.0.0.1:5192@evil.invalid', 'http://127.0.0.1:5192/api', 'http://192.168.0.1:5192',
  ]) {
    assert.throws(() => realFixture('m4', { ...env, E2E_BASE_URL: url }))
    if (url) assert.throws(() => realFixture('m4', { ...env, E2E_RESTORE_BASE_URL: url }))
  }
  assert.equal(realFixture('m4', env).testMatch, '**/mobile-m4-real.spec.ts')
  assert.throws(() => realFixture('m5', { ...env, E2E_REAL_SUITE: 'm5' }))
  const m5 = realFixture('m5', { E2E_REAL_SUITE: 'm5', E2E_BASE_URL: 'http://127.0.0.1:8140' })
  assert.equal(m5.testMatch, '**/mobile-m5-real.spec.ts')
})
