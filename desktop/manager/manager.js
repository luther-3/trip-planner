const statusTitle = document.getElementById('status-title')
const statusMessage = document.getElementById('status-message')
const statusDot = document.getElementById('status-dot')
const listenAddress = document.getElementById('listen-address')
const workspaceAddress = document.getElementById('workspace-address')
const openButton = document.getElementById('open-workspace')
const workspaceMessage = document.getElementById('workspace-message')
const exitButton = document.getElementById('exit-app')
const configurationBadge = document.getElementById('configuration-badge')
const configurationMessage = document.getElementById('configuration-message')
const configurationWarning = document.getElementById('configuration-warning')
const saveConfigurationButton = document.getElementById('save-configuration')
const discardConfigurationButton = document.getElementById('discard-configuration')
const configurationForm = document.getElementById('configuration-form')
const reuseTextService = document.getElementById('reuse-text-service')
const legacyLlmSummary = document.getElementById('legacy-llm-summary')
const ocrCapabilityNote = document.getElementById('ocr-capability-note')
const enableScreenshotFeatures = document.getElementById('enable-screenshot-features')
const enableScreenshotRow = document.getElementById('enable-screenshot-row')
const enableScreenshotNote = document.getElementById('enable-screenshot-note')

const INPUTS = Object.freeze({
  port: document.getElementById('service-port'),
  llm_base_url: document.getElementById('llm-base-url'),
  llm_model_id: document.getElementById('llm-model-id'),
  extraction_base_url: document.getElementById('extraction-base-url'),
  extraction_model_id: document.getElementById('extraction-model-id'),
  ocr_base_url: document.getElementById('ocr-base-url'),
  ocr_model_id: document.getElementById('ocr-model-id'),
  ocr_fallback_model_id: document.getElementById('ocr-fallback-model-id'),
})
const SECRET_INPUTS = Object.freeze(Object.fromEntries(
  [...document.querySelectorAll('[data-secret-input]')]
    .map((input) => [input.dataset.secretInput, input]),
))
const SECRET_STATUS = Object.freeze(Object.fromEntries(
  [...document.querySelectorAll('[data-secret-field]')]
    .map((control) => [control.dataset.secretField, control.querySelector('.secret-status')]),
))
const DEFAULT_VALUES = Object.freeze({
  port: 8000,
  llm_base_url: '',
  llm_model_id: '',
  extraction_base_url: '',
  extraction_model_id: '',
  ocr_base_url: '',
  ocr_model_id: '',
  ocr_fallback_model_id: '',
})
const FIELDSETS = [...document.querySelectorAll('#configuration-form fieldset')]

let serviceStatus = { phase: 'inspecting' }
let profileState = null
let configuration = null
let revision = null
let setupId = null
let setupAvailable = false
let fieldsEnabled = false
let busy = false
let workspaceOpening = false
let clearSecrets = new Set()
let baselineValues = { ...DEFAULT_VALUES }
let baselineReuseTextService = false

function render(status) {
  serviceStatus = status || { phase: 'idle' }
  const view = window.TripPlannerManagerView.formatManagerStatus(serviceStatus)
  statusTitle.textContent = view.title
  statusMessage.textContent = view.message
  statusDot.dataset.phase = view.phase
  listenAddress.textContent = view.listenAddress
  workspaceAddress.textContent = view.endpoint
  openButton.disabled = workspaceOpening || !view.canOpenWorkspace
  exitButton.disabled = !view.canExit
  updateConfigurationMessage()
}

function valuesFromForm() {
  const result = {}
  for (const [field, input] of Object.entries(INPUTS)) {
    if (field === 'port') {
      result.port = input.value === '' ? null : Number(input.value)
    } else {
      result[field] = input.value
    }
  }
  return result
}

function secretActionsFromForm() {
  const result = {}
  for (const [field, input] of Object.entries(SECRET_INPUTS)) {
    if (clearSecrets.has(field)) result[field] = { action: 'clear' }
    else if (input.value) result[field] = { action: 'set', value: input.value }
    else result[field] = { action: 'keep' }
  }
  return result
}

function hasUnsavedChanges() {
  const values = valuesFromForm()
  if (Object.keys(INPUTS).some((field) => values[field] !== baselineValues[field])) return true
  if (reuseTextService.checked !== baselineReuseTextService) return true
  if (enableScreenshotFeatures.checked) return true
  return clearSecrets.size > 0 || Object.values(SECRET_INPUTS).some((input) => input.value.length > 0)
}

function setBusy(value) {
  busy = value
  for (const fieldset of FIELDSETS) fieldset.disabled = !fieldsEnabled || busy
  updateReuseTextServiceFields()
  updateActionButtons()
}

function updateReuseTextServiceFields() {
  const disabled = !fieldsEnabled || busy || reuseTextService.checked
  for (const input of [
    INPUTS.extraction_base_url,
    INPUTS.extraction_model_id,
    SECRET_INPUTS.extraction_api_key,
    document.querySelector('[data-clear-secret="extraction_api_key"]'),
  ]) {
    if (input) input.disabled = disabled
  }
  reuseTextService.disabled = !fieldsEnabled || busy
  updateScreenshotEnableAction()
}

function secretWillBeAvailable(field) {
  if (clearSecrets.has(field)) return false
  return Boolean(SECRET_INPUTS[field]?.value || configuration?.secret_present?.[field])
}

function screenshotCredentialsComplete() {
  const values = valuesFromForm()
  const llmKey = secretWillBeAvailable('llm_api_key') || Boolean(configuration?.secret_present?.llm_effective_api_key)
  const extractionComplete = reuseTextService.checked
    ? Boolean(
      (values.llm_base_url || configuration?.values?.effective_llm_base_url)
      && (values.llm_model_id || configuration?.values?.effective_llm_model_id)
      && llmKey,
    )
    : Boolean(
      values.extraction_base_url && values.extraction_model_id && secretWillBeAvailable('extraction_api_key'),
    )
  return Boolean(
    values.ocr_base_url && values.ocr_model_id && secretWillBeAvailable('ocr_api_key')
    && extractionComplete && secretWillBeAvailable('amap_api_key'),
  )
}

function updateScreenshotEnableAction() {
  if (!enableScreenshotFeatures || !enableScreenshotRow || !enableScreenshotNote) return
  const flags = configuration?.capabilities || {}
  const alreadyEnabled = Boolean(
    flags.knowledge_worker_enabled
    && flags.knowledge_image_upload_enabled
    && flags.hotel_enabled
    && flags.hotel_image_upload_enabled
    && flags.hotel_list_enabled
    && flags.hotel_thin_flow_enabled,
  )
  const showAction = Boolean(fieldsEnabled && configuration && !alreadyEnabled)
  enableScreenshotRow.hidden = !showAction
  enableScreenshotNote.hidden = !showAction
  enableScreenshotFeatures.disabled = !showAction || busy || (!enableScreenshotFeatures.checked && !screenshotCredentialsComplete())
  if (showAction && !screenshotCredentialsComplete()) {
    enableScreenshotNote.textContent = '需要完整的 OCR、结构化抽取和高德服务凭据；勾选后本地校验会确认依赖。只更换密钥不会改变原功能开关。'
  } else {
    enableScreenshotNote.textContent = '这是一次性启用动作；不勾选或只更换密钥不会改变已有功能开关。本页不提供关闭旧功能。'
  }
}

function updateActionButtons() {
  updateScreenshotEnableAction()
  const canSave = Boolean(configuration && revision && ['ready', 'profile_incomplete'].includes(profileState))
  const canSetup = Boolean(setupAvailable || (profileState === 'setup_incomplete' && setupId))
  saveConfigurationButton.disabled = busy || (!canSave && !canSetup)
  discardConfigurationButton.disabled = busy || !hasUnsavedChanges()
  if (profileState === 'fresh' && setupAvailable) {
    saveConfigurationButton.textContent = '创建本机资料并保存'
  } else if (profileState === 'setup_incomplete' && setupId) {
    saveConfigurationButton.textContent = '继续本次初始化'
  } else {
    saveConfigurationButton.textContent = '校验并保存（不调用 API）'
  }
}

function showConfigurationWarning(message) {
  configurationWarning.hidden = !message
  configurationWarning.textContent = message || ''
}

function showWorkspaceMessage(message, { error = false } = {}) {
  workspaceMessage.hidden = !message
  workspaceMessage.textContent = message || ''
  workspaceMessage.dataset.state = error ? 'error' : 'info'
}

function workspaceFailureMessage(result) {
  if (result && result.reason === 'backend_not_ready') {
    return '本机规划服务尚未就绪。服务恢复后可再次点击“打开规划工作台”。'
  }
  if (result && result.reason === 'invalid_origin') {
    return '本机工作台地址未通过安全校验。请检查桌面服务状态后重试。'
  }
  return '规划工作台未能打开。请再次点击“打开规划工作台”重试；本机服务和已保存设置未受影响。'
}

async function openWorkspace() {
  if (workspaceOpening) return
  workspaceOpening = true
  openButton.disabled = true
  showWorkspaceMessage('正在打开规划工作台。')
  try {
    const result = await window.tripDesktop.openWorkspace()
    if (!result || result.opened !== true) {
      showWorkspaceMessage(workspaceFailureMessage(result), { error: true })
      return
    }
    showWorkspaceMessage('')
  } catch {
    showWorkspaceMessage(
      '桌面未能确认规划工作台已打开。请再次点击“打开规划工作台”重试；本机服务和已保存设置未受影响。',
      { error: true },
    )
  } finally {
    workspaceOpening = false
    const view = window.TripPlannerManagerView.formatManagerStatus(serviceStatus)
    openButton.disabled = !view.canOpenWorkspace
  }
}

function updateConfigurationMessage() {
  if (configuration && serviceStatus.phase === 'ready') {
    const currentPort = serviceStatus.port
    configurationMessage.textContent = `配置已读取。当前服务仍在使用已加载设置${currentPort ? `（端口 ${currentPort}）` : ''}；保存只影响下次启动。`
    return
  }
  if (profileState && window.TripPlannerManagerView) {
    configurationMessage.textContent = window.TripPlannerManagerView.formatConfigurationState(profileState)
  }
}

function setInputValues(values) {
  const source = values || DEFAULT_VALUES
  for (const [field, input] of Object.entries(INPUTS)) {
    const value = Object.hasOwn(source, field) ? source[field] : DEFAULT_VALUES[field]
    input.value = value === null || value === undefined ? '' : String(value)
  }
}

const showPassword = document.getElementById('show-password')
function setPasswordVisibility(visible) {
  SECRET_INPUTS.app_access_password.type = visible ? 'text' : 'password'
  showPassword.setAttribute('aria-pressed', String(visible))
  showPassword.textContent = visible ? '隐藏新密码' : '显示新密码'
}

function clearSecretInputs() {
  setPasswordVisibility(false)
  for (const input of Object.values(SECRET_INPUTS)) input.value = ''
  for (const field of clearSecrets) {
    const button = document.querySelector(`[data-clear-secret="${field}"]`)
    if (button) {
      button.dataset.cleared = 'false'
      button.textContent = '清除'
    }
  }
  clearSecrets = new Set()
}

function renderSecretState(secretPresent = {}) {
  for (const [field, status] of Object.entries(SECRET_STATUS)) {
    if (status) status.textContent = secretPresent[field] ? '（已配置；不会回填）' : '（未配置）'
  }
  clearSecretInputs()
}

function renderCapabilityNotes(currentConfiguration) {
  if (!currentConfiguration) {
    ocrCapabilityNote.textContent = '无法安全读取现有能力状态；首次设置时 OCR 可跳过，依赖它的入口将保持关闭。'
    return
  }
  const values = currentConfiguration.values
  const secrets = currentConfiguration.secret_present
  const flags = currentConfiguration.capabilities
  const ocrComplete = Boolean(secrets.ocr_api_key && values.ocr_base_url && values.ocr_model_id)
  const extractionComplete = Boolean(
    secrets.extraction_api_key && values.extraction_base_url && values.extraction_model_id,
  )
  if (flags.knowledge_image_upload_enabled && (!ocrComplete || !extractionComplete)) {
    ocrCapabilityNote.textContent = '现有资料启用了截图入口，但 OCR/抽取凭据不完整；本地校验会拒绝破坏此依赖的保存。'
  } else if (flags.knowledge_image_upload_enabled) {
    ocrCapabilityNote.textContent = '截图识别入口已启用。修改凭据只在下次启动生效。'
  } else if (ocrComplete && extractionComplete) {
    ocrCapabilityNote.textContent = 'OCR 与抽取凭据已配置；截图入口仍关闭，保存密钥不会自动改变现有功能开关。'
  } else {
    ocrCapabilityNote.textContent = '未配置完整 OCR/抽取时，截图识别及依赖 OCR 的入口保持关闭。'
  }
  if (flags.hotel_list_enabled || flags.hotel_thin_flow_enabled || flags.hotel_image_upload_enabled) {
    ocrCapabilityNote.textContent += ' 现有酒店功能开关已保留，不会由此表单重置。'
  }
}

function renderConfigurationResult(result, { keepEdits = false } = {}) {
  if (!result || result.ok !== true) {
    profileState = result && typeof result.state === 'string' ? result.state : null
    setupAvailable = Boolean(result && result.setup_available)
    setupId = result && typeof result.setup_id === 'string' ? result.setup_id : null
    configuration = null
    revision = result && typeof result.revision === 'string' ? result.revision : null
    fieldsEnabled = false
    enableScreenshotFeatures.checked = false
    for (const fieldset of FIELDSETS) fieldset.disabled = true
    updateReuseTextServiceFields()
    configurationBadge.textContent = '需要检查'
    configurationBadge.dataset.state = 'error'
    if (result && window.TripPlannerManagerView) {
      configurationMessage.textContent = window.TripPlannerManagerView.formatConfigurationError(result)
    } else {
      configurationMessage.textContent = '无法安全读取本机配置。'
    }
    showConfigurationWarning(result && result.code === 'profile_incomplete'
      ? '已有配置或资料缺失；没有创建新资料库。请恢复原配置与备份。'
      : '')
    updateActionButtons()
    return
  }

  profileState = result.state
  setupAvailable = result.setup_available === true
  setupId = typeof result.setup_id === 'string' ? result.setup_id : null
  revision = typeof result.revision === 'string' ? result.revision : null
  configuration = result.configuration || null
  const savedValues = configuration ? configuration.values : DEFAULT_VALUES
  if (!keepEdits) {
    setInputValues(savedValues)
    reuseTextService.checked = false
    enableScreenshotFeatures.checked = false
    // `configuration.values` also contains read-only legacy/effective display
    // fields. The baseline must match only the editable form controls.
    baselineValues = valuesFromForm()
    baselineReuseTextService = false
    renderSecretState(configuration ? configuration.secret_present : {})
  }

  fieldsEnabled = Boolean(
    setupAvailable
    || (profileState === 'setup_incomplete' && setupId)
    || (configuration && revision && ['ready', 'profile_incomplete'].includes(profileState)),
  )
  for (const fieldset of FIELDSETS) fieldset.disabled = !fieldsEnabled || busy
  updateReuseTextServiceFields()
  configurationBadge.textContent = profileState === 'fresh'
    ? '首次设置'
    : profileState === 'setup_incomplete'
      ? '可接续'
      : profileState === 'ready'
        ? '已配置'
        : '资料需恢复'
  configurationBadge.dataset.state = profileState

  if (configuration) {
    legacyLlmSummary.textContent = window.TripPlannerManagerView.formatEffectiveSource(configuration)
    renderCapabilityNotes(configuration)
    const effectiveUrl = configuration.values.effective_llm_base_url || ''
    showConfigurationWarning(configuration.http_url_fields.length || effectiveUrl.startsWith('http://')
      ? '当前包含 HTTP 服务地址，连接未加密；仅在你信任的本机兼容服务中使用。'
      : '')
  } else {
    legacyLlmSummary.textContent = ''
    renderCapabilityNotes(null)
    showConfigurationWarning(profileState === 'profile_incomplete' || profileState === 'existing_incomplete'
      ? '已有资料/标记缺少配置或数据库；不会把它当新用户，也不会自动新建空库。'
      : '')
  }
  updateConfigurationMessage()
  updateActionButtons()
}

function refreshConfiguration({ keepEdits = false } = {}) {
  return window.tripDesktop.readConfiguration()
    .then((result) => renderConfigurationResult(result, { keepEdits }))
    .catch(() => renderConfigurationResult({ ok: false, code: 'control_failed' }))
}

function requestPayload() {
  return {
    values: valuesFromForm(),
    secrets: secretActionsFromForm(),
    reuse_text_service: reuseTextService.checked,
    ...(enableScreenshotFeatures.checked ? { enable_screenshot_features: true } : {}),
  }
}

function hasSetupInput(payload) {
  const valuesChanged = Object.keys(DEFAULT_VALUES).some((field) => payload.values[field] !== DEFAULT_VALUES[field])
  const hasSecretAction = Object.values(payload.secrets).some((action) => action.action !== 'keep')
  return valuesChanged || hasSecretAction || payload.reuse_text_service
}

function setupFieldsPresent(payload) {
  const values = payload.values
  const secrets = payload.secrets
  return Boolean(values.llm_base_url && values.llm_model_id
    && ['llm_api_key', 'amap_api_key', 'app_access_password'].every((field) => secrets[field]?.action === 'set'))
}

function localValidationMessage(payload) {
  if (profileState === 'fresh' && !setupFieldsPresent(payload)) {
    return '首次设置需要规划服务地址、模型名称、LLM API Key、高德服务端 Key 和电脑连接密码。'
  }
  if (profileState === 'setup_incomplete' && setupId && !payload.values.llm_base_url) {
    // A prepared setup owns its staged configuration and does not need secrets
    // re-entered. If no config was staged, the backend asks for required fields.
    return ''
  }
  if (enableScreenshotFeatures.checked && !screenshotCredentialsComplete()) {
    return '启用截图与酒店入口需要完整的 OCR、结构化抽取及高德服务凭据。'
  }
  if (!Number.isInteger(payload.values.port) || payload.values.port < 1 || payload.values.port > 65535) {
    return '端口必须是 1 到 65535 之间的整数。'
  }
  return ''
}

async function saveOrSetup() {
  if (busy) return
  const payload = requestPayload()
  const validation = localValidationMessage(payload)
  if (validation) {
    configurationMessage.textContent = validation
    return
  }
  const isSetup = setupAvailable || (profileState === 'setup_incomplete' && setupId)
  if (!isSetup && !revision) {
    configurationMessage.textContent = '当前配置没有可用版本号；为保护资料，不能保存。'
    return
  }
  setBusy(true)
  configurationMessage.textContent = isSetup
    ? '正在本机校验配置并初始化独立资料库；不会调用远端 API。'
    : '正在本机校验并保存；不会调用远端 API。'
  try {
    const setupPayload = setupId && !hasSetupInput(payload)
      ? { setup_id: setupId }
      : { ...(setupId ? { setup_id: setupId } : {}), ...payload }
    const result = isSetup
      ? await window.tripDesktop.setupProfile(setupPayload)
      : await window.tripDesktop.saveConfiguration({
        revision,
        ...payload,
      })
    clearSecretInputs()
    if (result && result.ok) {
      renderConfigurationResult(result)
      configurationMessage.textContent = isSetup
        ? '本机资料已创建并校验；服务状态见上方。没有进行任何 API 连通测试。'
        : '本机配置已校验并保存，下次启动生效。当前运行中的服务没有重启。'
      if (isSetup) {
        void openWorkspace()
      }
    } else {
      const message = window.TripPlannerManagerView.formatConfigurationError(result)
      if (isSetup) {
        await refreshConfiguration({ keepEdits: result && result.code !== 'profile_exists' })
      } else if (result && result.code === 'revision_conflict') {
        await refreshConfiguration()
        updateActionButtons()
      }
      configurationMessage.textContent = message
    }
  } catch {
    clearSecretInputs()
    await refreshConfiguration()
    configurationMessage.textContent = '本机配置操作未能确认结果；已重新读取本机状态。请复核后再操作；没有显示原始进程输出。'
  } finally {
    setBusy(false)
    updateActionButtons()
  }
}

function discardChanges() {
  if (busy) return
  setInputValues(baselineValues)
  reuseTextService.checked = baselineReuseTextService
  enableScreenshotFeatures.checked = false
  renderSecretState(configuration ? configuration.secret_present : {})
  configurationMessage.textContent = '已取消本次编辑；磁盘配置和资料均未更改。'
  updateActionButtons()
}

function requestExit() {
  if (busy) {
    configurationMessage.textContent = '本机设置正在提交或初始化；请等待操作结果后再退出。关闭窗口不会撤回已开始的本地写入。'
    return
  }
  if (hasUnsavedChanges() && !window.confirm('有未保存的本机设置；退出会丢弃本次编辑。要继续退出并停止本程序的服务吗？')) {
    return
  }
  exitButton.disabled = true
  void window.tripDesktop.exit().then((result) => {
    if (!result || result.accepted !== true) exitButton.disabled = false
  }).catch(() => { exitButton.disabled = false })
}

for (const input of Object.values(INPUTS)) {
  input.addEventListener('input', updateActionButtons)
  input.addEventListener('change', updateActionButtons)
}
reuseTextService.addEventListener('change', () => {
  updateReuseTextServiceFields()
  updateActionButtons()
})
enableScreenshotFeatures.addEventListener('change', updateActionButtons)
function markSecretEdited(field) {
    clearSecrets.delete(field)
    const button = document.querySelector(`[data-clear-secret="${field}"]`)
    if (button) {
      button.dataset.cleared = 'false'
      button.textContent = '清除'
    }
    updateActionButtons()
}
for (const [field, input] of Object.entries(SECRET_INPUTS)) {
  input.addEventListener('input', () => markSecretEdited(field))
}
showPassword.addEventListener('click', () => {
  setPasswordVisibility(SECRET_INPUTS.app_access_password.type === 'password')
})
document.getElementById('generate-password').addEventListener('click', () => {
  const input = SECRET_INPUTS.app_access_password
  if (input.value && !window.confirm('替换刚刚填写、尚未保存的新密码？')) return
  const bytes = window.crypto.getRandomValues(new Uint8Array(16))
  input.value = Array.from(bytes, byte => byte.toString(16).padStart(2, '0')).join('')
  setPasswordVisibility(false)
  markSecretEdited('app_access_password')
})
for (const button of document.querySelectorAll('[data-clear-secret]')) {
  button.addEventListener('click', () => {
    const field = button.dataset.clearSecret
    if (clearSecrets.has(field)) {
      clearSecrets.delete(field)
      button.dataset.cleared = 'false'
      button.textContent = '清除'
    } else {
      clearSecrets.add(field)
      SECRET_INPUTS[field].value = ''
      if (field === 'app_access_password') setPasswordVisibility(false)
      button.dataset.cleared = 'true'
      button.textContent = '撤销清除'
    }
    updateActionButtons()
  })
}

saveConfigurationButton.addEventListener('click', () => { void saveOrSetup() })
discardConfigurationButton.addEventListener('click', discardChanges)
openButton.addEventListener('click', () => { void openWorkspace() })
exitButton.addEventListener('click', requestExit)
window.tripDesktop.onStatus(render)
window.tripDesktop.onCloseRequest(requestExit)
void window.tripDesktop.getStatus().then(render).catch(() => {
  render({ phase: 'error', errorCode: 'desktop_startup_failed' })
})
void refreshConfiguration()
