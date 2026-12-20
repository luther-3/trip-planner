const path = require('node:path')
const { TextDecoder } = require('node:util')

const PROTOCOL_VERSION = 1
const MAX_PROTOCOL_LINE_BYTES = 16 * 1024
const SAFE_MACHINE_CODE = /^[a-z0-9_]{1,64}$/
const ALLOWED_HOSTS = new Set(['127.0.0.1', '0.0.0.0'])
const CHILD_FIELDS = {
  starting: ['protocol', 'type', 'nonce', 'pid'],
  ready: ['protocol', 'type', 'nonce', 'pid', 'host', 'port', 'origin'],
  error: ['protocol', 'type', 'nonce', 'pid', 'stage', 'code'],
  stop_accepted: ['protocol', 'type', 'nonce', 'pid'],
  stopped: ['protocol', 'type', 'nonce', 'pid'],
}
const INSPECT_ERROR_FIELDS = ['protocol', 'type', 'stage', 'code']
const INSPECT_ERROR_CODES = new Set([
  'config_not_found',
  'invalid_config',
  'packaged_root_required',
  'packaged_root_invalid',
  'config_inside_resources',
  'app_data_dir_not_explicit',
  'app_data_dir_must_be_absolute',
  'app_data_dir_missing',
  'data_dir_inside_resources',
  'database_missing',
  'database_outside_data_dir',
  'database_inside_resources',
  'frontend_dist_mismatch',
  'frontend_dist_missing',
])
const INSPECT_FIELDS = [
  'protocol', 'type', 'config_exists', 'config_valid', 'config_path',
  'app_env', 'app_version', 'host', 'port', 'origin', 'data_dir',
  'frontend_dist', 'llm_configured', 'amap_configured', 'mobile_enabled',
  'worker_enabled',
]

class ProtocolError extends Error {
  constructor(code) {
    super(code)
    this.name = 'ProtocolError'
    this.code = code
  }
}

function fail(code) {
  throw new ProtocolError(code)
}

function hasOnlyFields(record, fields) {
  return Object.keys(record).every((key) => fields.includes(key))
}

function parseJsonLine(buffer) {
  const bytes = Buffer.isBuffer(buffer) ? buffer : Buffer.from(String(buffer), 'utf8')
  if (bytes.length > MAX_PROTOCOL_LINE_BYTES) fail('line_too_large')
  let source
  try {
    source = new TextDecoder('utf-8', { fatal: true }).decode(bytes)
  } catch {
    fail('invalid_utf8')
  }
  if (!source.length) fail('empty_line')
  let parsed
  try {
    parsed = JSON.parse(source)
  } catch {
    fail('invalid_json')
  }
  if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) fail('invalid_record')
  return parsed
}

class JsonLineDecoder {
  constructor({ onRecord, onError, maxLineBytes = MAX_PROTOCOL_LINE_BYTES }) {
    if (typeof onRecord !== 'function' || typeof onError !== 'function') {
      throw new TypeError('JSONL callbacks are required')
    }
    if (!Number.isInteger(maxLineBytes) || maxLineBytes < 1 || maxLineBytes > MAX_PROTOCOL_LINE_BYTES) {
      throw new TypeError('Invalid JSONL limit')
    }
    this.onRecord = onRecord
    this.onError = onError
    this.maxLineBytes = maxLineBytes
    this.pending = Buffer.alloc(0)
    this.failed = false
  }

  push(chunk) {
    if (this.failed) return
    const incoming = Buffer.isBuffer(chunk) ? chunk : Buffer.from(chunk)
    this.pending = this.pending.length
      ? Buffer.concat([this.pending, incoming])
      : Buffer.from(incoming)

    while (!this.failed) {
      const newline = this.pending.indexOf(0x0a)
      if (newline < 0) {
        if (this.pending.length > this.maxLineBytes) this.#report('line_too_large')
        return
      }
      if (newline > this.maxLineBytes) {
        this.#report('line_too_large')
        return
      }
      let line = this.pending.subarray(0, newline)
      this.pending = this.pending.subarray(newline + 1)
      if (line.length && line[line.length - 1] === 0x0d) line = line.subarray(0, -1)
      try {
        this.onRecord(parseJsonLine(line))
      } catch (error) {
        this.#report(error instanceof ProtocolError ? error.code : 'record_rejected')
      }
    }
  }

  end() {
    if (!this.failed && this.pending.length) this.#report('truncated_line')
  }

  #report(code) {
    if (this.failed) return
    this.failed = true
    this.pending = Buffer.alloc(0)
    this.onError(new ProtocolError(code))
  }
}

function isValidPort(value) {
  return Number.isInteger(value) && value >= 1 && value <= 65535
}

function loopbackOrigin(port) {
  return `http://127.0.0.1:${port}`
}

function validateInspectRecord(record, { expectedConfigPath } = {}) {
  if (!record || typeof record !== 'object' || Array.isArray(record)) fail('invalid_inspect')
  if (!hasOnlyFields(record, INSPECT_FIELDS)) fail('unexpected_field')
  if (INSPECT_FIELDS.some((field) => !Object.hasOwn(record, field))) fail('invalid_inspect')
  if (record.protocol !== PROTOCOL_VERSION || record.type !== 'inspect') fail('invalid_inspect')
  if (typeof record.config_exists !== 'boolean' || typeof record.config_valid !== 'boolean') fail('invalid_inspect')
  if (typeof record.host !== 'string' || record.host.length > 255) fail('invalid_inspect')
  if (!Number.isInteger(record.port) || record.port < 0 || record.port > 65535) fail('invalid_inspect')
  if (typeof record.origin !== 'string' || record.origin.length > 512) fail('invalid_inspect')
  if (typeof record.config_path !== 'string' || !path.isAbsolute(record.config_path)) fail('invalid_inspect')
  if (expectedConfigPath && path.resolve(record.config_path) !== path.resolve(expectedConfigPath)) {
    fail('config_path_mismatch')
  }
  if (!['development', 'production', 'test'].includes(record.app_env)) fail('invalid_inspect')
  if (typeof record.app_version !== 'string' || !record.app_version || record.app_version.length > 100) {
    fail('invalid_inspect')
  }
  for (const field of ['data_dir', 'frontend_dist']) {
    if (typeof record[field] !== 'string' || !path.isAbsolute(record[field])) fail('invalid_inspect')
  }
  for (const field of ['llm_configured', 'amap_configured', 'mobile_enabled', 'worker_enabled']) {
    if (typeof record[field] !== 'boolean') fail('invalid_inspect')
  }
  if (!record.config_exists) fail('config_missing')
  if (!record.config_valid) fail('config_invalid')
  if (!ALLOWED_HOSTS.has(record.host) || !isValidPort(record.port)) fail('invalid_inspect')
  if (record.origin !== loopbackOrigin(record.port)) fail('invalid_inspect')
  return record
}

function validateInspectErrorRecord(record) {
  if (!record || typeof record !== 'object' || Array.isArray(record)) fail('invalid_inspect_error')
  if (!hasOnlyFields(record, INSPECT_ERROR_FIELDS)
    || INSPECT_ERROR_FIELDS.some((field) => !Object.hasOwn(record, field))) {
    fail('invalid_inspect_error')
  }
  if (record.protocol !== PROTOCOL_VERSION
    || record.type !== 'inspect_error'
    || record.stage !== 'config'
    || !INSPECT_ERROR_CODES.has(record.code)) {
    fail('invalid_inspect_error')
  }
  return record
}

function validateChildRecord(record, identity, state = {}) {
  if (!record || typeof record !== 'object' || Array.isArray(record)) fail('invalid_record')
  if (record.protocol !== PROTOCOL_VERSION || typeof record.type !== 'string') fail('invalid_record')
  const fields = CHILD_FIELDS[record.type]
  if (!fields) fail('unknown_event')
  if (!hasOnlyFields(record, fields)) fail('unexpected_field')
  if (fields.some((field) => !Object.hasOwn(record, field))) fail('invalid_record')
  if (record.nonce !== identity.nonce || record.pid !== identity.pid) fail('identity_mismatch')

  if (record.type === 'starting') {
    if (state.started) fail('invalid_transition')
    return record
  }
  if (record.type === 'ready') {
    if (!state.started) fail('invalid_transition')
    const expected = identity.expected
    if (
      record.host !== expected.host
      || record.port !== expected.port
      || record.origin !== expected.origin
      || !isValidPort(record.port)
    ) fail('ready_mismatch')
    return record
  }
  if (record.type === 'error') {
    if (!['config', 'bind', 'app_import', 'startup', 'health', 'protocol'].includes(record.stage)) {
      fail('invalid_error')
    }
    if (typeof record.code !== 'string' || !SAFE_MACHINE_CODE.test(record.code)) fail('invalid_error')
    return record
  }
  if (record.type === 'stop_accepted') {
    if (!state.started || state.stopAccepted) fail('invalid_transition')
    return record
  }
  if (record.type === 'stopped') {
    if (!state.stopAccepted || state.stopped) fail('invalid_transition')
    return record
  }
  return record
}

module.exports = {
  PROTOCOL_VERSION,
  MAX_PROTOCOL_LINE_BYTES,
  ProtocolError,
  JsonLineDecoder,
  parseJsonLine,
  loopbackOrigin,
  validateInspectRecord,
  validateInspectErrorRecord,
  INSPECT_ERROR_CODES,
  validateChildRecord,
}
