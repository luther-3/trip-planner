const test = require('node:test')
const assert = require('node:assert/strict')
const { EventEmitter } = require('node:events')
const { PassThrough, Writable } = require('node:stream')

const {
  ConfigurationManager,
  ConfigurationManagerError,
  CONTROL_PROTOCOL_VERSION,
  extractConfigurationIpcPayload,
} = require('../src/configuration-manager')

const CONFIG_VIEW = {
  values: {
    port: 8000,
    llm_base_url: 'https://llm.example.test/v1',
    llm_model_id: 'planner-v1',
    extraction_base_url: '',
    extraction_model_id: '',
    ocr_base_url: '',
    ocr_model_id: '',
    ocr_fallback_model_id: '',
    legacy_openai_base_url: 'https://api.openai.com/v1',
    legacy_openai_model: 'gpt-4',
    effective_llm_base_url: 'https://llm.example.test/v1',
    effective_llm_model_id: 'planner-v1',
  },
  secret_present: {
    llm_api_key: false,
    extraction_api_key: false,
    ocr_api_key: false,
    amap_api_key: false,
    amap_web_js_key: false,
    amap_security_js_code: false,
    app_access_password: false,
    legacy_openai_api_key: false,
    llm_effective_api_key: false,
  },
  effective_sources: { api_key: 'missing', base_url: 'llm', model_id: 'llm' },
  capabilities: {
    mobile_enabled: true,
    knowledge_worker_enabled: false,
    knowledge_image_upload_enabled: false,
    hotel_enabled: false,
    hotel_image_upload_enabled: false,
    hotel_list_enabled: false,
    hotel_thin_flow_enabled: false,
  },
  http_url_fields: [],
}

function readResult() {
  return {
    protocol: CONTROL_PROTOCOL_VERSION,
    type: 'desktop_configuration_result',
    ok: true,
    operation: 'read',
    state: 'fresh',
    setup_available: true,
    setup_id: null,
  }
}

function makeRunner({ onRequest, timeoutMs = 1000 } = {}) {
  const spawnCalls = []
  let active = 0
  let maxActive = 0
  class FakeChild extends EventEmitter {
    constructor(command, args, options) {
      super()
      this.pid = 4321
      this.exitCode = null
      this.signalCode = null
      this.stdout = new PassThrough()
      this.stderr = new PassThrough()
      const chunks = []
      const child = this
      this.stdin = new Writable({
        write(chunk, _encoding, callback) {
          chunks.push(Buffer.from(chunk))
          callback()
        },
        final(callback) {
          active += 1
          maxActive = Math.max(maxActive, active)
          const request = JSON.parse(Buffer.concat(chunks).toString('utf8'))
          const finish = () => {
            const response = onRequest ? onRequest(request, command, args, options) : readResult()
            child.stdout.end(`${JSON.stringify(response)}\n`)
            child.stderr.end('stderr is drained, not surfaced\n')
            active -= 1
            child.exitCode = 0
            callback()
            queueMicrotask(() => child.emit('close', 0, null))
          }
          setTimeout(finish, 5)
        },
      })
    }

    kill() {
      this.signalCode = 'SIGTERM'
      this.stdout.end()
      this.stderr.end()
      queueMicrotask(() => this.emit('close', null, this.signalCode))
      return true
    }
  }

  const runner = new ConfigurationManager({
    commandPath: 'C:\\repo\\.venv\\Scripts\\python.exe',
    commandPrefixArgs: ['C:\\repo\\backend\\desktop_entry.py'],
    workingDirectory: 'C:\\repo',
    environmentMode: 'source',
    configPath: 'C:\\temp\\profile\\config\\desktop.env',
    userDataPath: 'C:\\temp\\profile',
    frontendDist: 'C:\\repo\\frontend\\dist',
    pythonPath: 'C:\\repo\\.venv\\Scripts\\python.exe',
    sitePackagesPath: 'C:\\repo\\.venv\\Lib\\site-packages',
    venvScriptsPath: 'C:\\repo\\.venv\\Scripts',
    spawnProcess: (command, args, options) => {
      const child = new FakeChild(command, args, options)
      spawnCalls.push({ command, args, options, child })
      return child
    },
    environment: { PATH: 'C:\\Windows\\System32', OPENAI_API_KEY: 'environment-secret' },
    readTimeoutMs: timeoutMs,
    writeTimeoutMs: timeoutMs,
    setupTimeoutMs: timeoutMs,
  })
  return {
    runner,
    spawnCalls,
    get maxActive() { return maxActive },
  }
}

test('configuration control uses fixed argv, sanitized environment, stdin secrets, and strict safe DTOs', async () => {
  let received
  const harness = makeRunner({
    onRequest(request, command, args, options) {
      received = { request, command, args, options }
      return {
        protocol: 1,
        type: 'desktop_configuration_result',
        ok: true,
        operation: 'save',
        state: 'ready',
        revision: 'a'.repeat(64),
        changed: true,
        configuration: CONFIG_VIEW,
        apply_state: 'next_start',
      }
    },
  })
  const payload = {
    revision: 'b'.repeat(64),
    values: { port: 18791, llm_base_url: 'http://127.0.0.1:18792/v1', llm_model_id: 'fake-model' },
    secrets: { llm_api_key: { action: 'set', value: 'stdin-only-secret-sentinel' } },
    enable_screenshot_features: true,
  }
  const result = await harness.runner.run({
    protocol: 1,
    operation: 'save',
    ...payload,
  })

  assert.equal(result.ok, true)
  assert.equal(received.command, 'C:\\repo\\.venv\\Scripts\\python.exe')
  assert.deepEqual(received.args, [
    'C:\\repo\\backend\\desktop_entry.py',
    'control', '--config', 'C:\\temp\\profile\\config\\desktop.env',
    '--user-data-dir', 'C:\\temp\\profile',
    '--frontend-dist', 'C:\\repo\\frontend\\dist',
  ])
  assert.equal(received.options.shell, false)
  assert.equal(received.options.windowsHide, true)
  assert.equal(received.options.env.OPENAI_API_KEY, undefined)
  assert.equal(received.options.env.TRIP_PLANNER_ENV_FILE, 'C:\\temp\\profile\\config\\desktop.env')
  assert.equal(received.request.secrets.llm_api_key.value, 'stdin-only-secret-sentinel')
  assert.equal(received.request.enable_screenshot_features, true)
  assert.equal(JSON.stringify(received.args).includes('stdin-only-secret-sentinel'), false)
  assert.equal(JSON.stringify(received.options.env).includes('stdin-only-secret-sentinel'), false)
  assert.equal(JSON.stringify(result).includes('stdin-only-secret-sentinel'), false)
  assert.equal(payload.secrets.llm_api_key.value, '')
  assert.equal(harness.spawnCalls.length, 1)
})

test('configuration runner serializes concurrent reads and rejects renderer extras before spawning', async () => {
  const harness = makeRunner()
  const [first, second] = await Promise.all([
    harness.runner.run({ protocol: 1, operation: 'read' }),
    harness.runner.run({ protocol: 1, operation: 'read' }),
  ])
  assert.equal(first.state, 'fresh')
  assert.equal(second.state, 'fresh')
  assert.equal(harness.maxActive, 1)
  assert.equal(harness.spawnCalls.length, 2)

  await assert.rejects(
    harness.runner.run({ protocol: 1, operation: 'read', configPath: 'C:\\secret.env' }),
    (error) => error instanceof ConfigurationManagerError && error.code === 'invalid_request',
  )
  assert.equal(harness.spawnCalls.length, 2)
  await assert.rejects(
    harness.runner.run({
      protocol: 1,
      operation: 'save',
      revision: 'b'.repeat(64),
      values: {},
      secrets: {},
      enable_screenshot_features: 'true',
    }),
    (error) => error instanceof ConfigurationManagerError && error.code === 'invalid_request',
  )
  assert.equal(harness.spawnCalls.length, 2)
})

test('configuration IPC accepts only zero read arguments and one save/setup payload', () => {
  const payload = { revision: 'a'.repeat(64), secrets: { llm_api_key: { action: 'keep' } } }
  assert.equal(extractConfigurationIpcPayload('read', []), undefined)
  assert.equal(extractConfigurationIpcPayload('save', [payload]), payload)
  assert.equal(extractConfigurationIpcPayload('setup', [payload]), payload)
  for (const [operation, args] of [
    ['read', [payload]],
    ['save', []],
    ['save', [payload, { secret: 'extra-argument-sentinel' }]],
    ['setup', [payload, { path: 'D:\\arbitrary' }]],
  ]) {
    assert.throws(
      () => extractConfigurationIpcPayload(operation, args),
      (error) => error instanceof ConfigurationManagerError && error.code === 'invalid_request',
    )
  }
})

test('configuration runner rejects unexpected control output and drains stderr without exposing it', async () => {
  const harness = makeRunner({
    onRequest() {
      return { ...readResult(), api_key: 'unexpected-secret-output' }
    },
  })
  await assert.rejects(
    harness.runner.run({ protocol: 1, operation: 'read' }),
    (error) => error instanceof ConfigurationManagerError && error.code === 'control_output_invalid',
  )
})

test('configuration runner preserves the existing safe invalid_config DTO and rejects unknown codes', async () => {
  const safeHarness = makeRunner({
    onRequest() {
      return {
        protocol: 1,
        type: 'desktop_configuration_result',
        ok: false,
        operation: 'status',
        code: 'invalid_config',
      }
    },
  })
  const safeResult = await safeHarness.runner.run({ protocol: 1, operation: 'status' })
  assert.equal(safeResult.ok, false)
  assert.equal(safeResult.code, 'invalid_config')

  const unknownHarness = makeRunner({
    onRequest() {
      return {
        protocol: 1,
        type: 'desktop_configuration_result',
        ok: false,
        operation: 'read',
        code: 'arbitrary_untrusted_failure',
      }
    },
  })
  await assert.rejects(
    unknownHarness.runner.run({ protocol: 1, operation: 'read' }),
    (error) => error instanceof ConfigurationManagerError && error.code === 'control_output_invalid',
  )
})

test('configuration runner times out and closes only its one-shot control child', async () => {
  let child
  const harness = makeRunner({ timeoutMs: 5 })
  harness.runner.spawnProcess = (_command, _args, _options) => {
    const created = new EventEmitter()
    created.stdout = new PassThrough()
    created.stderr = new PassThrough()
    created.stdin = new Writable({ write(_chunk, _encoding, callback) { callback() } })
    created.kill = () => {
      created.exitCode = null
      created.signalCode = 'SIGTERM'
      created.stdout.end()
      created.stderr.end()
      queueMicrotask(() => created.emit('close', null, 'SIGTERM'))
      return true
    }
    child = created
    return created
  }
  await assert.rejects(
    harness.runner.run({ protocol: 1, operation: 'read' }),
    (error) => error instanceof ConfigurationManagerError && error.code === 'control_timeout',
  )
  assert.equal(child.signalCode, 'SIGTERM')
})
