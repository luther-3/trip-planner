const { spawn } = require('node:child_process')
const path = require('node:path')
const { TextDecoder } = require('node:util')

const { createChildEnvironment } = require('./backend-manager')

const CONTROL_PROTOCOL_VERSION = 1
const MAX_CONTROL_REQUEST_BYTES = 64 * 1024
const MAX_CONTROL_OUTPUT_BYTES = 64 * 1024
const SAFE_ERROR_CODES = new Set([
  'config_path_invalid', 'user_data_path_invalid', 'frontend_path_invalid', 'packaged_root_invalid',
  'unsafe_path', 'configuration_busy', 'request_too_large', 'invalid_utf8', 'invalid_json',
  'invalid_request', 'unknown_field', 'invalid_field', 'invalid_url', 'config_not_found',
  'config_too_large', 'config_invalid', 'invalid_config', 'config_duplicate_key', 'config_multiline_value',
  'profile_marker_invalid', 'profile_marker_conflict', 'profile_target_mismatch', 'setup_incomplete',
  'setup_not_allowed', 'profile_exists', 'setup_id_mismatch', 'incomplete_credential_group',
  'required_credential', 'reuse_text_service_unavailable', 'protected_setting_changed',
  'revision_conflict', 'write_failed', 'file_read_failed', 'database_initialize_failed',
  'database_validation_failed', 'database_missing', 'setup_target_conflict', 'setup_publish_failed',
  'internal_error',
])
const REQUEST_TEXT_FIELDS = new Set([
  'llm_base_url', 'llm_model_id', 'extraction_base_url', 'extraction_model_id',
  'ocr_base_url', 'ocr_model_id', 'ocr_fallback_model_id',
])
const REQUEST_SECRET_FIELDS = new Set([
  'llm_api_key', 'extraction_api_key', 'ocr_api_key', 'amap_api_key', 'amap_web_js_key',
  'amap_security_js_code', 'app_access_password',
])
const REQUEST_VALUE_FIELDS = new Set([...REQUEST_TEXT_FIELDS, 'port'])
const ERROR_FIELDS = new Set([
  ...REQUEST_VALUE_FIELDS, ...REQUEST_SECRET_FIELDS, 'openai_api_key', 'openai_base_url',
  'openai_model', 'legacy_openai_base_url', 'llm_effective_api_key',
])
const PROFILE_STATES = new Set([
  'fresh', 'setup_incomplete', 'profile_incomplete', 'existing_incomplete', 'setup_unavailable', 'ready',
])
const REVISION_RE = /^[0-9a-f]{64}$/
const SETUP_ID_RE = /^[0-9a-f]{32}$/
const BASE_URL_FIELDS = new Set(['llm_base_url', 'extraction_base_url', 'ocr_base_url'])
const SECRET_PRESENT_FIELDS = new Set([
  'llm_api_key', 'extraction_api_key', 'ocr_api_key', 'amap_api_key', 'amap_web_js_key',
  'amap_security_js_code', 'app_access_password', 'legacy_openai_api_key', 'llm_effective_api_key',
])
const EFFECTIVE_SOURCE_FIELDS = new Set(['api_key', 'base_url', 'model_id'])
const CAPABILITY_FIELDS = new Set([
  'mobile_enabled', 'knowledge_worker_enabled', 'knowledge_image_upload_enabled', 'hotel_enabled',
  'hotel_image_upload_enabled', 'hotel_list_enabled', 'hotel_thin_flow_enabled',
])
const CONFIG_VALUE_FIELDS = new Set([
  'port', 'llm_base_url', 'llm_model_id', 'extraction_base_url', 'extraction_model_id',
  'ocr_base_url', 'ocr_model_id', 'ocr_fallback_model_id', 'legacy_openai_base_url',
  'legacy_openai_model', 'effective_llm_base_url', 'effective_llm_model_id',
])

class ConfigurationManagerError extends Error {
  constructor(code) {
    super(code)
    this.name = 'ConfigurationManagerError'
    this.code = SAFE_ERROR_CODES.has(code) || (typeof code === 'string' && code.startsWith('control_'))
      ? code
      : 'control_failed'
  }
}

function isRecord(value) {
  return Boolean(value && typeof value === 'object' && !Array.isArray(value))
}

function exactKeys(value, required, optional = []) {
  if (!isRecord(value)) return false
  const allowed = new Set([...required, ...optional])
  return required.every((key) => Object.hasOwn(value, key))
    && Object.keys(value).every((key) => allowed.has(key))
}

function normalizeValues(values) {
  if (!isRecord(values)) throw new ConfigurationManagerError('invalid_request')
  const normalized = {}
  for (const [field, value] of Object.entries(values)) {
    if (!REQUEST_VALUE_FIELDS.has(field)) throw new ConfigurationManagerError('unknown_field')
    if (field === 'port') {
      if (!Number.isInteger(value) || value < 1 || value > 65535) {
        throw new ConfigurationManagerError('invalid_field')
      }
      normalized[field] = value
    } else {
      if (typeof value !== 'string' || value.length > (BASE_URL_FIELDS.has(field) ? 2048 : 256)) {
        throw new ConfigurationManagerError('invalid_field')
      }
      normalized[field] = value
    }
  }
  return normalized
}

function normalizeSecretActions(secrets) {
  if (!isRecord(secrets)) throw new ConfigurationManagerError('invalid_request')
  const normalized = {}
  for (const [field, action] of Object.entries(secrets)) {
    if (!REQUEST_SECRET_FIELDS.has(field) || !isRecord(action)) {
      throw new ConfigurationManagerError('unknown_field')
    }
    if (action.action === 'set' && exactKeys(action, ['action', 'value'])) {
      if (typeof action.value !== 'string' || action.value.length > (field === 'app_access_password' ? 1024 : 4096)) {
        throw new ConfigurationManagerError('invalid_field')
      }
      normalized[field] = { action: 'set', value: action.value }
    } else if (['keep', 'clear'].includes(action.action) && exactKeys(action, ['action'])) {
      normalized[field] = { action: action.action }
    } else {
      throw new ConfigurationManagerError('invalid_field')
    }
  }
  return normalized
}

function normalizeRequest(request) {
  if (!isRecord(request) || request.protocol !== CONTROL_PROTOCOL_VERSION || !Number.isInteger(request.protocol)) {
    throw new ConfigurationManagerError('invalid_request')
  }
  if (request.operation === 'read' || request.operation === 'status') {
    if (!exactKeys(request, ['protocol', 'operation'])) throw new ConfigurationManagerError('invalid_request')
    return { protocol: CONTROL_PROTOCOL_VERSION, operation: request.operation }
  }
  if (request.operation === 'save') {
    if (!exactKeys(request, ['protocol', 'operation', 'revision', 'values', 'secrets'], [
      'reuse_text_service', 'enable_screenshot_features',
    ])) {
      throw new ConfigurationManagerError('invalid_request')
    }
    if (typeof request.revision !== 'string' || !REVISION_RE.test(request.revision)) {
      throw new ConfigurationManagerError('invalid_request')
    }
    if (Object.hasOwn(request, 'reuse_text_service') && typeof request.reuse_text_service !== 'boolean') {
      throw new ConfigurationManagerError('invalid_request')
    }
    if (Object.hasOwn(request, 'enable_screenshot_features')
      && typeof request.enable_screenshot_features !== 'boolean') {
      throw new ConfigurationManagerError('invalid_request')
    }
    return {
      protocol: CONTROL_PROTOCOL_VERSION,
      operation: 'save',
      revision: request.revision,
      values: normalizeValues(request.values),
      secrets: normalizeSecretActions(request.secrets),
      reuse_text_service: request.reuse_text_service === true,
      ...(request.enable_screenshot_features === true ? { enable_screenshot_features: true } : {}),
    }
  }
  if (request.operation === 'setup') {
    if (!exactKeys(request, ['protocol', 'operation'], ['setup_id', 'values', 'secrets', 'reuse_text_service'])) {
      throw new ConfigurationManagerError('invalid_request')
    }
    if (Object.hasOwn(request, 'setup_id')
      && (typeof request.setup_id !== 'string' || !SETUP_ID_RE.test(request.setup_id))) {
      throw new ConfigurationManagerError('invalid_request')
    }
    if (Object.hasOwn(request, 'reuse_text_service') && typeof request.reuse_text_service !== 'boolean') {
      throw new ConfigurationManagerError('invalid_request')
    }
    const normalized = {
      protocol: CONTROL_PROTOCOL_VERSION,
      operation: 'setup',
      reuse_text_service: request.reuse_text_service === true,
    }
    if (Object.hasOwn(request, 'setup_id')) normalized.setup_id = request.setup_id
    if (Object.hasOwn(request, 'values')) normalized.values = normalizeValues(request.values)
    if (Object.hasOwn(request, 'secrets')) normalized.secrets = normalizeSecretActions(request.secrets)
    if (!Object.hasOwn(normalized, 'setup_id') && (!normalized.values || !normalized.secrets)) {
      throw new ConfigurationManagerError('invalid_request')
    }
    return normalized
  }
  throw new ConfigurationManagerError('invalid_request')
}

function extractConfigurationIpcPayload(operation, args) {
  if (!Array.isArray(args)) throw new ConfigurationManagerError('invalid_request')
  if (operation === 'read' || operation === 'status') {
    if (args.length !== 0) throw new ConfigurationManagerError('invalid_request')
    return undefined
  }
  if (operation === 'save' || operation === 'setup') {
    if (args.length !== 1) throw new ConfigurationManagerError('invalid_request')
    return args[0]
  }
  throw new ConfigurationManagerError('invalid_request')
}

function assertSafeConfiguration(value) {
  const common = ['protocol', 'type', 'ok', 'operation']
  if (!isRecord(value) || value.protocol !== CONTROL_PROTOCOL_VERSION
    || value.type !== 'desktop_configuration_result' || typeof value.ok !== 'boolean'
    || !['read', 'status', 'save', 'setup'].includes(value.operation)) {
    throw new ConfigurationManagerError('control_output_invalid')
  }
  if (!value.ok) {
    const allowed = new Set([...common, 'code', 'field', 'state', 'setup_available', 'setup_id', 'revision'])
    if (Object.keys(value).some((key) => !allowed.has(key))
      || typeof value.code !== 'string' || !SAFE_ERROR_CODES.has(value.code)) {
      throw new ConfigurationManagerError('control_output_invalid')
    }
    if (Object.hasOwn(value, 'field') && (typeof value.field !== 'string' || !ERROR_FIELDS.has(value.field))) {
      throw new ConfigurationManagerError('control_output_invalid')
    }
    if (Object.hasOwn(value, 'state') && !PROFILE_STATES.has(value.state)) {
      throw new ConfigurationManagerError('control_output_invalid')
    }
    if (Object.hasOwn(value, 'setup_available') && typeof value.setup_available !== 'boolean') {
      throw new ConfigurationManagerError('control_output_invalid')
    }
    if (Object.hasOwn(value, 'setup_id') && value.setup_id !== null
      && (typeof value.setup_id !== 'string' || !SETUP_ID_RE.test(value.setup_id))) {
      throw new ConfigurationManagerError('control_output_invalid')
    }
    if (Object.hasOwn(value, 'revision')
      && (typeof value.revision !== 'string' || !REVISION_RE.test(value.revision))) {
      throw new ConfigurationManagerError('control_output_invalid')
    }
    if (Object.hasOwn(value, 'state') && value.state === 'setup_incomplete'
      && (typeof value.setup_id !== 'string' || !SETUP_ID_RE.test(value.setup_id))) {
      throw new ConfigurationManagerError('control_output_invalid')
    }
    return value
  }

  let allowed
  if (value.operation === 'read') {
    allowed = new Set([...common, 'state', 'setup_available', 'setup_id', 'revision', 'configuration'])
    if (!Object.hasOwn(value, 'state') || !Object.hasOwn(value, 'setup_available')
      || !Object.hasOwn(value, 'setup_id') || !PROFILE_STATES.has(value.state)
      || typeof value.setup_available !== 'boolean') {
      throw new ConfigurationManagerError('control_output_invalid')
    }
  } else if (value.operation === 'status') {
    allowed = new Set([...common, 'state', 'setup_available', 'setup_id'])
    if (!Object.hasOwn(value, 'state') || !Object.hasOwn(value, 'setup_available')
      || !Object.hasOwn(value, 'setup_id') || !PROFILE_STATES.has(value.state)
      || typeof value.setup_available !== 'boolean') {
      throw new ConfigurationManagerError('control_output_invalid')
    }
  } else if (value.operation === 'save') {
    allowed = new Set([...common, 'state', 'revision', 'changed', 'configuration', 'apply_state'])
    if (!PROFILE_STATES.has(value.state) || typeof value.changed !== 'boolean' || value.apply_state !== 'next_start') {
      throw new ConfigurationManagerError('control_output_invalid')
    }
  } else {
    allowed = new Set([...common, 'state', 'setup_available', 'setup_id', 'revision', 'configuration', 'apply_state'])
    if (value.state !== 'ready' || value.setup_available !== false
      || typeof value.setup_id !== 'string' || !SETUP_ID_RE.test(value.setup_id)
      || value.apply_state !== 'next_start') {
      throw new ConfigurationManagerError('control_output_invalid')
    }
  }
  if (Object.keys(value).some((key) => !allowed.has(key))) {
    throw new ConfigurationManagerError('control_output_invalid')
  }
  if (Object.hasOwn(value, 'revision')
    && (typeof value.revision !== 'string' || !REVISION_RE.test(value.revision))) {
    throw new ConfigurationManagerError('control_output_invalid')
  }
  if (Object.hasOwn(value, 'setup_id') && value.setup_id !== null
    && (typeof value.setup_id !== 'string' || !SETUP_ID_RE.test(value.setup_id))) {
    throw new ConfigurationManagerError('control_output_invalid')
  }
  if (value.operation === 'read' && value.state !== 'fresh' && Object.hasOwn(value, 'setup_available')
    && value.setup_available && value.state !== 'ready') {
    throw new ConfigurationManagerError('control_output_invalid')
  }
  if (value.operation === 'read' && value.state === 'fresh' && value.setup_available !== true) {
    throw new ConfigurationManagerError('control_output_invalid')
  }
  if (value.operation === 'read' && value.state !== 'fresh' && value.setup_id
    && value.state !== 'setup_incomplete') {
    throw new ConfigurationManagerError('control_output_invalid')
  }
  if ((value.operation === 'read' || value.operation === 'status')
    && value.state === 'setup_incomplete'
    && (typeof value.setup_id !== 'string' || !SETUP_ID_RE.test(value.setup_id))) {
    throw new ConfigurationManagerError('control_output_invalid')
  }
  if ((value.operation === 'read' || value.operation === 'status')
    && value.state !== 'setup_incomplete' && value.setup_id !== null) {
    throw new ConfigurationManagerError('control_output_invalid')
  }
  if ((value.operation === 'read' || value.operation === 'status')
    && value.setup_available !== (value.state === 'fresh')) {
    throw new ConfigurationManagerError('control_output_invalid')
  }
  if (Object.hasOwn(value, 'configuration')) validateConfigurationView(value.configuration)
  if (value.operation === 'read' && value.state === 'ready'
    && (!Object.hasOwn(value, 'revision') || !Object.hasOwn(value, 'configuration'))) {
    throw new ConfigurationManagerError('control_output_invalid')
  }
  if (value.operation === 'save' && (!Object.hasOwn(value, 'revision') || !Object.hasOwn(value, 'configuration'))) {
    throw new ConfigurationManagerError('control_output_invalid')
  }
  if (value.operation === 'setup' && (!Object.hasOwn(value, 'revision') || !Object.hasOwn(value, 'configuration'))) {
    throw new ConfigurationManagerError('control_output_invalid')
  }
  return value
}

function validateConfigurationView(configuration) {
  if (!exactKeys(configuration, ['values', 'secret_present', 'effective_sources', 'capabilities', 'http_url_fields'])) {
    throw new ConfigurationManagerError('control_output_invalid')
  }
  const { values, secret_present: secrets, effective_sources: sources, capabilities, http_url_fields: httpFields } = configuration
  if (!exactKeys(values, [...CONFIG_VALUE_FIELDS])) throw new ConfigurationManagerError('control_output_invalid')
  for (const [key, value] of Object.entries(values)) {
    if (key === 'port') {
      if (!Number.isInteger(value) || value < 1 || value > 65535) throw new ConfigurationManagerError('control_output_invalid')
    } else if (typeof value !== 'string' || value.length > 4096 || /[\0\r\n]/.test(value)) {
      throw new ConfigurationManagerError('control_output_invalid')
    }
    if (BASE_URL_FIELDS.has(key) || key === 'legacy_openai_base_url' || key === 'effective_llm_base_url') {
      validateSafeUrl(value)
    }
    if (['llm_model_id', 'extraction_model_id', 'ocr_model_id', 'ocr_fallback_model_id',
      'legacy_openai_model', 'effective_llm_model_id'].includes(key) && value.length > 256) {
      throw new ConfigurationManagerError('control_output_invalid')
    }
  }
  if (!exactKeys(secrets, [...SECRET_PRESENT_FIELDS])
    || Object.values(secrets).some((value) => typeof value !== 'boolean')) {
    throw new ConfigurationManagerError('control_output_invalid')
  }
  if (!exactKeys(sources, [...EFFECTIVE_SOURCE_FIELDS])
    || !['llm', 'openai', 'missing'].includes(sources.api_key)
    || !['llm', 'openai'].includes(sources.base_url)
    || !['llm', 'openai'].includes(sources.model_id)) {
    throw new ConfigurationManagerError('control_output_invalid')
  }
  if (!exactKeys(capabilities, [...CAPABILITY_FIELDS])
    || Object.values(capabilities).some((value) => typeof value !== 'boolean')) {
    throw new ConfigurationManagerError('control_output_invalid')
  }
  if (!Array.isArray(httpFields) || httpFields.length > BASE_URL_FIELDS.size
    || httpFields.some((field) => !BASE_URL_FIELDS.has(field))
    || new Set(httpFields).size !== httpFields.length) {
    throw new ConfigurationManagerError('control_output_invalid')
  }
}

function validateSafeUrl(value) {
  if (!value) return
  let parsed
  try {
    parsed = new URL(value)
  } catch {
    throw new ConfigurationManagerError('control_output_invalid')
  }
  if (!['http:', 'https:'].includes(parsed.protocol)
    || !parsed.hostname
    || parsed.username
    || parsed.password
    || parsed.search
    || parsed.hash) {
    throw new ConfigurationManagerError('control_output_invalid')
  }
}

function scrubRequestSecrets(request) {
  if (!isRecord(request) || !isRecord(request.secrets)) return
  for (const action of Object.values(request.secrets)) {
    if (isRecord(action) && typeof action.value === 'string') action.value = ''
  }
}

class ConfigurationManager {
  constructor({
    commandPath,
    commandPrefixArgs = [],
    workingDirectory,
    environmentMode,
    configPath,
    userDataPath,
    frontendDist,
    packagedRoot = null,
    pythonPath,
    sitePackagesPath,
    venvScriptsPath,
    spawnProcess = spawn,
    environment = process.env,
    readTimeoutMs = 20000,
    writeTimeoutMs = 30000,
    setupTimeoutMs = 90000,
    maxOutputBytes = MAX_CONTROL_OUTPUT_BYTES,
  }) {
    for (const [name, value] of Object.entries({
      commandPath, workingDirectory, configPath, userDataPath, frontendDist,
    })) {
      if (typeof value !== 'string' || !path.isAbsolute(value)) throw new TypeError(`${name} must be absolute`)
    }
    if (packagedRoot !== null && (typeof packagedRoot !== 'string' || !path.isAbsolute(packagedRoot))) {
      throw new TypeError('packagedRoot must be absolute')
    }
    if (!['source', 'packaged'].includes(environmentMode)) throw new TypeError('Invalid configuration process mode')
    if (!Array.isArray(commandPrefixArgs) || commandPrefixArgs.some((value) => typeof value !== 'string')) {
      throw new TypeError('commandPrefixArgs must be strings')
    }
    if (environmentMode === 'source') {
      if (![pythonPath, sitePackagesPath, venvScriptsPath].every((value) => typeof value === 'string' && path.isAbsolute(value))) {
        throw new TypeError('Source configuration runtime paths must be absolute')
      }
      if (commandPrefixArgs.length !== 1) throw new TypeError('Source control command requires one fixed entry script')
    } else if (commandPrefixArgs.length !== 0 || !packagedRoot) {
      throw new TypeError('Packaged control command requires only a frozen root')
    }
    if (!Number.isInteger(maxOutputBytes) || maxOutputBytes < 1024 || maxOutputBytes > 256 * 1024) {
      throw new TypeError('Invalid configuration output limit')
    }
    this.commandPath = path.resolve(commandPath)
    this.commandPrefixArgs = Object.freeze(commandPrefixArgs.map((value) => path.isAbsolute(value) ? path.resolve(value) : value))
    this.workingDirectory = path.resolve(workingDirectory)
    this.environmentMode = environmentMode
    this.configPath = path.resolve(configPath)
    this.userDataPath = path.resolve(userDataPath)
    this.frontendDist = path.resolve(frontendDist)
    this.packagedRoot = packagedRoot ? path.resolve(packagedRoot) : null
    this.pythonPath = pythonPath
    this.sitePackagesPath = sitePackagesPath
    this.venvScriptsPath = venvScriptsPath
    this.spawnProcess = spawnProcess
    this.environment = environment
    this.readTimeoutMs = readTimeoutMs
    this.writeTimeoutMs = writeTimeoutMs
    this.setupTimeoutMs = setupTimeoutMs
    this.maxOutputBytes = maxOutputBytes
    this._queue = Promise.resolve()
  }

  run(rawRequest) {
    let request
    try {
      request = normalizeRequest(rawRequest)
    } catch (error) {
      scrubRequestSecrets(rawRequest)
      return Promise.reject(error instanceof ConfigurationManagerError
        ? error
        : new ConfigurationManagerError('invalid_request'))
    }
    const task = this._queue.then(() => this.#execute(request))
    this._queue = task.then(() => undefined, () => undefined)
    return task.finally(() => {
      scrubRequestSecrets(request)
      scrubRequestSecrets(rawRequest)
    })
  }

  #execute(request) {
    const args = [
      ...this.commandPrefixArgs,
      'control', '--config', this.configPath,
      '--user-data-dir', this.userDataPath,
      '--frontend-dist', this.frontendDist,
      ...(this.packagedRoot ? ['--packaged-root', this.packagedRoot] : []),
    ]
    const input = Buffer.from(JSON.stringify(request), 'utf8')
    if (input.length > MAX_CONTROL_REQUEST_BYTES) {
      input.fill(0)
      return Promise.reject(new ConfigurationManagerError('request_too_large'))
    }
    const timeoutMs = request.operation === 'setup'
      ? this.setupTimeoutMs
      : request.operation === 'read' || request.operation === 'status' ? this.readTimeoutMs : this.writeTimeoutMs
    let child
    try {
      child = this.spawnProcess(this.commandPath, args, {
        cwd: this.workingDirectory,
        env: createChildEnvironment({
          configPath: this.configPath,
          environmentMode: this.environmentMode,
          pythonPath: this.pythonPath,
          sitePackagesPath: this.sitePackagesPath,
          venvScriptsPath: this.venvScriptsPath,
          source: this.environment,
        }),
        shell: false,
        windowsHide: true,
        stdio: ['pipe', 'pipe', 'pipe'],
      })
    } catch {
      input.fill(0)
      return Promise.reject(new ConfigurationManagerError('control_spawn_failed'))
    }
    return new Promise((resolve, reject) => {
      const outputChunks = []
      let outputBytes = 0
      let failureCode = null
      let finished = false
      const timeout = setTimeout(() => {
        failureCode = 'control_timeout'
        try { child.kill() } catch {}
      }, timeoutMs)
      const fail = (code) => {
        if (finished) return
        finished = true
        clearTimeout(timeout)
        reject(new ConfigurationManagerError(code))
      }
      child.stdout.on('data', (chunk) => {
        if (failureCode) return
        const bytes = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk)
        outputBytes += bytes.length
        if (outputBytes > this.maxOutputBytes) {
          failureCode = 'control_output_too_large'
          try { child.kill() } catch {}
          return
        }
        outputChunks.push(Buffer.from(bytes))
      })
      child.stderr.on('data', () => {})
      child.once('error', () => {
        failureCode = failureCode || 'control_spawn_failed'
      })
      child.once('close', (code, signal) => {
        if (finished) return
        finished = true
        clearTimeout(timeout)
        input.fill(0)
        if (failureCode) {
          reject(new ConfigurationManagerError(failureCode))
          return
        }
        if (signal || code !== 0) {
          reject(new ConfigurationManagerError('control_process_failed'))
          return
        }
        let text
        try {
          text = new TextDecoder('utf-8', { fatal: true }).decode(Buffer.concat(outputChunks))
        } catch {
          reject(new ConfigurationManagerError('control_output_invalid'))
          return
        }
        const trimmed = text.trim()
        if (!trimmed || /[\r\n]/.test(trimmed)) {
          reject(new ConfigurationManagerError('control_output_invalid'))
          return
        }
        let result
        try {
          result = assertSafeConfiguration(JSON.parse(trimmed))
        } catch (error) {
          reject(error instanceof ConfigurationManagerError ? error : new ConfigurationManagerError('control_output_invalid'))
          return
        }
        if (result.operation !== request.operation) {
          reject(new ConfigurationManagerError('control_output_invalid'))
          return
        }
        resolve(result)
      })
      child.stdin.on('error', () => {
        failureCode = failureCode || 'control_input_failed'
      })
      try {
        child.stdin.end(input, () => input.fill(0))
      } catch {
        input.fill(0)
        failureCode = 'control_input_failed'
        try { child.kill() } catch {}
      }
    })
  }
}

module.exports = {
  CONTROL_PROTOCOL_VERSION,
  MAX_CONTROL_REQUEST_BYTES,
  MAX_CONTROL_OUTPUT_BYTES,
  SAFE_ERROR_CODES,
  ConfigurationManagerError,
  ConfigurationManager,
  normalizeRequest,
  extractConfigurationIpcPayload,
  assertSafeConfiguration,
}
