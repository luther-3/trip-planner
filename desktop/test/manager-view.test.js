const test = require('node:test')
const assert = require('node:assert/strict')

const {
  formatManagerStatus,
  formatConfigurationState,
  formatConfigurationError,
  formatEffectiveSource,
  CONFIGURATION_ERROR_COPY,
  ERROR_COPY,
} = require('../src/manager-view')
const { INSPECT_ERROR_CODES } = require('../src/protocol')

test('ready manager status exposes only the local origin and enables the workspace action', () => {
  const view = formatManagerStatus({
    phase: 'ready',
    host: '0.0.0.0',
    port: 8791,
    origin: 'http://127.0.0.1:8791',
    dataDir: 'D:\\private\\data',
    frontendDist: 'D:\\repo\\frontend\\dist',
    appVersion: '1.0.0',
    llmConfigured: true,
    amapConfigured: true,
  })
  assert.equal(view.title, '服务已就绪')
  assert.equal(view.listenAddress, '0.0.0.0:8791')
  assert.equal(view.endpoint, 'http://127.0.0.1:8791')
  assert.equal(view.canOpenWorkspace, true)
  assert.equal(view.canExit, true)
  assert.equal(JSON.stringify(view).includes('D:\\private'), false)
  assert.equal(JSON.stringify(view).includes('llmConfigured'), false)
})

test('startup manager copy is mode-neutral while source-runtime errors stay specific', () => {
  const inspecting = formatManagerStatus({ phase: 'inspecting' })
  assert.equal(inspecting.message, '正在确认外置配置与资料位置。')
  assert.doesNotMatch(`${inspecting.title}${inspecting.message}`, /源码模式/)

  const missingPython = formatManagerStatus({ phase: 'error', errorCode: 'python_executable_missing' })
  assert.equal(missingPython.message, '找不到源码虚拟环境对应的 Python 解释器。')
})

test('port conflicts and stop delays are explained without exposing paths or raw child output', () => {
  const conflict = formatManagerStatus({ phase: 'error', errorCode: 'address_in_use' })
  assert.match(conflict.message, /没有接管或结束/)
  assert.equal(conflict.canOpenWorkspace, false)

  const stopping = formatManagerStatus({ phase: 'stopping', errorCode: 'stop_still_waiting' })
  assert.match(stopping.message, /不会强制结束/)
  assert.equal(stopping.canExit, true)

  const privateFailure = formatManagerStatus({
    phase: 'error',
    errorCode: 'unexpected_secret',
    childOutput: 'OPENAI_API_KEY=hidden',
    dataDir: 'D:\\private\\data',
  })
  assert.equal(privateFailure.message, '请根据下方提示检查运行环境或端口配置。')
  assert.equal(JSON.stringify(privateFailure).includes('hidden'), false)
  assert.equal(JSON.stringify(privateFailure).includes('D:\\private'), false)
})

test('packaged inspect failures have safe human-readable copy for every fixed error code', () => {
  for (const errorCode of INSPECT_ERROR_CODES) {
    assert.equal(typeof ERROR_COPY[errorCode], 'string', `missing manager copy for ${errorCode}`)
    const view = formatManagerStatus({
      phase: 'error',
      errorCode,
      configPath: 'D:\\private\\config\\desktop.env',
      dataDir: 'D:\\private\\data',
    })
    assert.notEqual(view.message, '请根据下方提示检查运行环境或端口配置。')
    assert.doesNotMatch(view.message, /D:\\private|OPENAI_API_KEY/i)
  }
})

test('configuration states and errors explain recovery without echoing paths, URLs, or secrets', () => {
  for (const [code, message] of Object.entries(CONFIGURATION_ERROR_COPY)) {
    const rendered = formatConfigurationError({
      code,
      field: 'llm_api_key',
      configPath: 'D:\\private\\desktop.env',
      apiKey: 'secret-sentinel',
      url: 'https://user:password@example.invalid/?api_key=secret',
    })
    assert.equal(typeof rendered, 'string', `missing safe copy for ${code}`)
    assert.ok(message)
    assert.doesNotMatch(rendered, /D:\\private|secret-sentinel|password@example|api_key=secret/)
  }
  assert.match(formatConfigurationState('fresh'), /明确创建/)
  assert.match(formatConfigurationState('profile_incomplete'), /不会把它当新用户/)
  assert.match(formatConfigurationState('unknown_state'), /首次初始化已禁用/)
})

test('configuration source copy warns when clearing LLM does not disable legacy OPENAI fallback', () => {
  const legacy = formatEffectiveSource({
    effective_sources: { api_key: 'openai', base_url: 'openai', model_id: 'llm' },
  })
  assert.match(legacy, /清除 LLM_API_KEY 不会停用旧兼容密钥/)
  assert.doesNotMatch(legacy, /secret|password/i)
})
