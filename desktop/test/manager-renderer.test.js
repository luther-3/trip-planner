const test = require('node:test')
const assert = require('node:assert/strict')
const fs = require('node:fs')
const path = require('node:path')
const vm = require('node:vm')

const managerSource = fs.readFileSync(path.join(__dirname, '..', 'manager', 'manager.js'), 'utf8')

const EDITABLE_VALUES = {
  port: 8000,
  llm_base_url: 'https://llm.example.invalid/v1',
  llm_model_id: 'planner-before',
  extraction_base_url: '',
  extraction_model_id: '',
  ocr_base_url: '',
  ocr_model_id: '',
  ocr_fallback_model_id: '',
}

function readyResult({ revision = 'revision-before', values = {}, secretPresent = {}, capabilities = {} } = {}) {
  return {
    ok: true,
    state: 'ready',
    revision,
    setup_available: false,
    setup_id: null,
    configuration: {
      values: {
        ...EDITABLE_VALUES,
        ...values,
        // These are intentionally displayed by the manager but are not form inputs.
        legacy_openai_base_url: 'https://legacy.example.invalid/v1',
        legacy_openai_model: 'legacy-planner',
        effective_llm_base_url: 'https://llm.example.invalid/v1',
        effective_llm_model_id: 'planner-before',
        effective_llm_api_key_source: 'llm',
      },
      secret_present: {
        llm_api_key: true,
        llm_effective_api_key: true,
        extraction_api_key: false,
        ocr_api_key: false,
        amap_api_key: false,
        amap_web_js_key: false,
        amap_security_js_code: false,
        app_access_password: true,
        ...secretPresent,
      },
      effective_sources: { api_key: 'llm', base_url: 'llm', model_id: 'llm' },
      capabilities: {
        knowledge_worker_enabled: false,
        knowledge_image_upload_enabled: false,
        hotel_enabled: false,
        hotel_image_upload_enabled: false,
        hotel_list_enabled: false,
        hotel_thin_flow_enabled: false,
        ...capabilities,
      },
      http_url_fields: [],
    },
  }
}

class ElementFixture {
  constructor({ id = '', dataset = {} } = {}) {
    this.id = id
    this.dataset = { ...dataset }
    this.value = ''
    this.checked = false
    this.disabled = false
    this.hidden = false
    this.textContent = ''
    this.listeners = new Map()
    this.secretStatus = null
  }

  addEventListener(type, listener) {
    const listeners = this.listeners.get(type) || []
    listeners.push(listener)
    this.listeners.set(type, listeners)
  }

  setAttribute(name, value) { this[name] = value }

  dispatch(type) {
    for (const listener of this.listeners.get(type) || []) listener({ target: this })
  }

  click() {
    this.dispatch('click')
  }

  querySelector(selector) {
    return selector === '.secret-status' ? this.secretStatus : null
  }
}

function createRenderer({ onSave = null, onOpenWorkspace = null, initialRead = readyResult() } = {}) {
  const idNames = [
    'show-password', 'generate-password',
    'status-title', 'status-message', 'status-dot', 'listen-address', 'workspace-address',
    'open-workspace', 'workspace-message', 'exit-app', 'configuration-badge', 'configuration-message',
    'configuration-warning', 'save-configuration', 'discard-configuration',
    'configuration-form', 'reuse-text-service', 'legacy-llm-summary', 'ocr-capability-note',
    'enable-screenshot-features', 'enable-screenshot-row', 'enable-screenshot-note',
    'service-port', 'llm-base-url', 'llm-model-id', 'extraction-base-url',
    'extraction-model-id', 'ocr-base-url', 'ocr-model-id', 'ocr-fallback-model-id',
  ]
  const elements = new Map(idNames.map((id) => [id, new ElementFixture({ id })]))
  const fieldsets = ['planner-fields', 'extraction-fields', 'ocr-fields', 'amap-fields', 'mobile-fields']
    .map((id) => new ElementFixture({ id }))
  const secretFields = [
    'llm_api_key', 'extraction_api_key', 'ocr_api_key', 'amap_api_key',
    'amap_web_js_key', 'amap_security_js_code', 'app_access_password',
  ]
  const secretInputs = secretFields.map((field) => new ElementFixture({ dataset: { secretInput: field } }))
  const clearButtons = secretFields.map((field) => new ElementFixture({ dataset: { clearSecret: field } }))
  const secretControls = secretFields.map((field) => {
    const control = new ElementFixture({ dataset: { secretField: field } })
    control.secretStatus = new ElementFixture()
    return control
  })
  const confirmCalls = []
  const exitCalls = []
  const saveCalls = []
  const readCalls = []
  const openCalls = []
  const read = initialRead

  const document = {
    getElementById(id) {
      return elements.get(id) || new ElementFixture({ id })
    },
    querySelectorAll(selector) {
      if (selector === '#configuration-form fieldset') return fieldsets
      if (selector === '[data-secret-input]') return secretInputs
      if (selector === '[data-secret-field]') return secretControls
      if (selector === '[data-clear-secret]') return clearButtons
      return []
    },
    querySelector(selector) {
      const match = /^\[data-clear-secret="([^"]+)"\]$/.exec(selector)
      return match ? clearButtons.find((button) => button.dataset.clearSecret === match[1]) || null : null
    },
  }

  const window = {
    crypto: require('node:crypto').webcrypto,
    TripPlannerManagerView: {
      formatManagerStatus(status) {
        return {
          title: status.phase === 'ready' ? '服务已就绪' : '服务状态',
          message: '本机测试状态。',
          phase: status.phase,
          listenAddress: '',
          endpoint: '',
          canOpenWorkspace: status.phase === 'ready',
          canExit: true,
        }
      },
      formatConfigurationState() { return '本机配置状态。' },
      formatConfigurationError() { return '本机配置操作失败。' },
      formatEffectiveSource() { return '有效配置来源摘要。' },
    },
    confirm(message) {
      confirmCalls.push(message)
      return false
    },
    tripDesktop: {
      onStatus(listener) { this.statusListener = listener },
      onCloseRequest(listener) { this.closeRequestListener = listener },
      getStatus() { return Promise.resolve({ phase: 'ready', port: 8000 }) },
      readConfiguration() {
        readCalls.push(true)
        return Promise.resolve(read)
      },
      saveConfiguration(payload) {
        saveCalls.push(JSON.parse(JSON.stringify(payload)))
        return Promise.resolve(onSave ? onSave(payload, read) : readyResult({ revision: 'revision-after-save' }))
      },
      setupProfile() { throw new Error('unexpected setup in ready-profile renderer test') },
      openWorkspace() {
        openCalls.push(true)
        return Promise.resolve(onOpenWorkspace ? onOpenWorkspace() : { opened: true, reused: false })
      },
      exit() {
        exitCalls.push(true)
        return Promise.resolve({ accepted: true })
      },
    },
  }
  const context = vm.createContext({ document, window })
  vm.runInContext(managerSource, context, { filename: 'desktop/manager/manager.js' })

  return {
    elements,
    secretInputs,
    secretControls,
    confirmCalls,
    exitCalls,
    saveCalls,
    readCalls,
    openCalls,
    async settle() {
      await new Promise((resolve) => setImmediate(resolve))
    },
    requestClose() {
      window.tripDesktop.closeRequestListener()
    },
  }
}

test('generate a new connection password locally; reveal is explicit and discard clears it', async () => {
  const renderer = createRenderer()
  await renderer.settle()
  const password = renderer.secretInputs.find(input => input.dataset.secretInput === 'app_access_password')
  renderer.elements.get('generate-password').click()
  assert.match(password.value, /^[0-9a-f]{32}$/)
  assert.equal(password.type, 'password')
  assert.equal(renderer.saveCalls.length, 0)
  renderer.elements.get('show-password').click()
  assert.equal(password.type, 'text')
  renderer.elements.get('discard-configuration').click()
  assert.equal(password.type, 'password')
  assert.equal(password.value, '')
})

test('a ready read with legacy/effective display fields is clean and ordinary exit needs no confirmation', async () => {
  const renderer = createRenderer()
  await renderer.settle()

  assert.equal(renderer.readCalls.length, 1)
  assert.equal(renderer.elements.get('discard-configuration').disabled, true)
  renderer.requestClose()
  assert.equal(renderer.confirmCalls.length, 0)
  assert.equal(renderer.exitCalls.length, 1)
})

test('a failed workspace open is visible and the same button can retry successfully', async () => {
  let attempts = 0
  const renderer = createRenderer({
    onOpenWorkspace() {
      attempts += 1
      if (attempts === 1) return { opened: false, reason: 'load_failed' }
      if (attempts === 2) return Promise.reject(new Error('fixture-only IPC rejection'))
      return { opened: true, reused: false }
    },
  })
  await renderer.settle()

  renderer.elements.get('open-workspace').click()
  await renderer.settle()
  const message = renderer.elements.get('workspace-message')
  assert.equal(renderer.openCalls.length, 1)
  assert.equal(message.hidden, false)
  assert.equal(message.dataset.state, 'error')
  assert.match(message.textContent, /再次点击“打开规划工作台”重试/)
  assert.equal(renderer.elements.get('open-workspace').disabled, false)

  renderer.elements.get('open-workspace').click()
  await renderer.settle()
  assert.equal(renderer.openCalls.length, 2)
  assert.equal(message.hidden, false)
  assert.equal(message.dataset.state, 'error')

  renderer.elements.get('open-workspace').click()
  await renderer.settle()
  assert.equal(renderer.openCalls.length, 3)
  assert.equal(message.hidden, true)
})

test('workspace-open clicks are serialized while the host is still loading', async () => {
  let resolveOpen
  const renderer = createRenderer({
    onOpenWorkspace: () => new Promise((resolve) => { resolveOpen = resolve }),
  })
  await renderer.settle()
  const button = renderer.elements.get('open-workspace')

  button.click()
  button.click()
  assert.equal(renderer.openCalls.length, 1)
  assert.equal(button.disabled, true)
  assert.match(renderer.elements.get('workspace-message').textContent, /正在打开/)

  resolveOpen({ opened: true, reused: false })
  await renderer.settle()
  assert.equal(button.disabled, false)
  assert.equal(renderer.elements.get('workspace-message').hidden, true)
})

test('editing an input is dirty; discard restores editable values and secret write-only state to clean', async () => {
  const renderer = createRenderer()
  await renderer.settle()
  const modelInput = renderer.elements.get('llm-model-id')
  const llmSecret = renderer.secretInputs.find((input) => input.dataset.secretInput === 'llm_api_key')
  const llmSecretStatus = renderer.secretControls.find((control) => control.dataset.secretField === 'llm_api_key').secretStatus

  modelInput.value = 'planner-edited'
  modelInput.dispatch('input')
  llmSecret.value = 'new-one-time-secret'
  llmSecret.dispatch('input')
  assert.equal(renderer.elements.get('discard-configuration').disabled, false)
  assert.equal(llmSecretStatus.textContent, '（已配置；不会回填）')

  renderer.requestClose()
  assert.equal(renderer.confirmCalls.length, 1)
  assert.equal(renderer.exitCalls.length, 0)

  renderer.elements.get('discard-configuration').click()
  assert.equal(modelInput.value, 'planner-before')
  assert.equal(llmSecret.value, '')
  assert.equal(llmSecretStatus.textContent, '（已配置；不会回填）')
  assert.equal(renderer.elements.get('discard-configuration').disabled, true)

  renderer.requestClose()
  assert.equal(renderer.confirmCalls.length, 1)
  assert.equal(renderer.exitCalls.length, 1)
})

test('a successful save accepts current editable values and returns the form to clean', async () => {
  let expectedSavedValues = null
  const renderer = createRenderer({
    onSave(payload, before) {
      expectedSavedValues = JSON.parse(JSON.stringify(payload.values))
      return readyResult({
        revision: 'revision-after-save',
        values: {
          ...before.configuration.values,
          ...payload.values,
          effective_llm_model_id: payload.values.llm_model_id,
        },
        secretPresent: { llm_api_key: true },
      })
    },
  })
  await renderer.settle()
  renderer.elements.get('llm-model-id').value = 'planner-saved'
  renderer.elements.get('llm-model-id').dispatch('input')
  const llmSecret = renderer.secretInputs.find((input) => input.dataset.secretInput === 'llm_api_key')
  llmSecret.value = 'replacement-secret'
  llmSecret.dispatch('input')
  assert.equal(renderer.elements.get('discard-configuration').disabled, false)

  renderer.elements.get('save-configuration').click()
  await renderer.settle()

  assert.equal(renderer.saveCalls.length, 1)
  assert.equal(renderer.saveCalls[0].revision, 'revision-before')
  assert.deepEqual(renderer.saveCalls[0].values, expectedSavedValues)
  assert.equal(renderer.saveCalls[0].values.port, 8000)
  assert.equal(renderer.saveCalls[0].values.llm_base_url, 'https://llm.example.invalid/v1')
  assert.equal(Object.hasOwn(renderer.saveCalls[0].values, 'effective_llm_model_id'), false)
  assert.deepEqual(renderer.saveCalls[0].secrets.llm_api_key, { action: 'set', value: 'replacement-secret' })
  assert.deepEqual(renderer.saveCalls[0].secrets.app_access_password, { action: 'keep' })
  assert.equal(llmSecret.value, '')
  assert.equal(renderer.elements.get('discard-configuration').disabled, true)

  renderer.elements.get('exit-app').click()
  assert.equal(renderer.confirmCalls.length, 0)
  assert.equal(renderer.exitCalls.length, 1)
})

test('screenshot capability opt-in is one-shot and omitted from later ordinary saves', async () => {
  const enabledCapabilities = {
    knowledge_worker_enabled: true,
    knowledge_image_upload_enabled: true,
    hotel_enabled: true,
    hotel_image_upload_enabled: true,
    hotel_list_enabled: true,
    hotel_thin_flow_enabled: true,
  }
  const initialRead = readyResult({
    values: {
      extraction_base_url: 'https://extract.example.invalid/v1',
      extraction_model_id: 'extractor-v1',
      ocr_base_url: 'https://ocr.example.invalid/v1',
      ocr_model_id: 'ocr-v1',
    },
    secretPresent: {
      llm_api_key: true,
      llm_effective_api_key: true,
      extraction_api_key: true,
      ocr_api_key: true,
      amap_api_key: true,
    },
  })
  let renderer
  renderer = createRenderer({
    initialRead,
    onSave(payload, before) {
      return readyResult({
        revision: `revision-${renderer.saveCalls.length}`,
        values: { ...before.configuration.values, ...payload.values },
        secretPresent: {
          llm_api_key: true,
          llm_effective_api_key: true,
          extraction_api_key: true,
          ocr_api_key: true,
          amap_api_key: true,
        },
        capabilities: enabledCapabilities,
      })
    },
  })
  await renderer.settle()

  const enable = renderer.elements.get('enable-screenshot-features')
  assert.equal(enable.disabled, false)
  enable.checked = true
  enable.dispatch('change')
  assert.equal(renderer.elements.get('discard-configuration').disabled, false)

  renderer.elements.get('save-configuration').click()
  await renderer.settle()
  assert.equal(renderer.saveCalls[0].enable_screenshot_features, true)
  assert.equal(enable.checked, false)
  assert.equal(renderer.elements.get('discard-configuration').disabled, true)
  assert.equal(renderer.elements.get('enable-screenshot-row').hidden, true)

  renderer.elements.get('llm-model-id').value = 'planner-next-save'
  renderer.elements.get('llm-model-id').dispatch('input')
  renderer.elements.get('save-configuration').click()
  await renderer.settle()
  assert.equal(Object.hasOwn(renderer.saveCalls[1], 'enable_screenshot_features'), false)
  assert.equal(renderer.elements.get('discard-configuration').disabled, true)
})
