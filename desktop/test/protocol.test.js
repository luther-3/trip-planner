const test = require('node:test')
const assert = require('node:assert/strict')
const { PassThrough } = require('node:stream')

const {
  MAX_PROTOCOL_LINE_BYTES,
  ProtocolError,
  JsonLineDecoder,
  validateInspectRecord,
  validateInspectErrorRecord,
  INSPECT_ERROR_CODES,
  validateChildRecord,
} = require('../src/protocol')

const inspection = {
  protocol: 1,
  type: 'inspect',
  config_exists: true,
  config_valid: true,
  config_path: 'D:\\temp\\trip\\desktop.env',
  app_env: 'production',
  app_version: '1.0.0',
  host: '127.0.0.1',
  port: 8791,
  origin: 'http://127.0.0.1:8791',
  data_dir: 'D:\\temp\\trip\\data',
  frontend_dist: 'D:\\temp\\trip\\dist',
  llm_configured: false,
  amap_configured: false,
  mobile_enabled: false,
  worker_enabled: false,
}

test('JSONL decoder accepts split UTF-8 records and enforces a byte limit', () => {
  const stream = new PassThrough()
  const records = []
  const errors = []
  const decoder = new JsonLineDecoder({
    onRecord: (record) => records.push(record),
    onError: (error) => errors.push(error),
  })
  stream.on('data', (chunk) => decoder.push(chunk))
  stream.on('end', () => decoder.end())
  stream.write(Buffer.from('{"message":"旅行'))
  stream.end(Buffer.from('计划"}\n'))

  assert.deepEqual(records, [{ message: '旅行计划' }])
  assert.deepEqual(errors, [])
  assert.equal(MAX_PROTOCOL_LINE_BYTES, 16 * 1024)
})

test('JSONL decoder rejects malformed, oversized, and truncated lines without leaking input', () => {
  const errors = []
  const decoder = new JsonLineDecoder({ onRecord() {}, onError: (error) => errors.push(error) })
  decoder.push(Buffer.from('{not-json}\n'))
  assert.equal(errors[0].code, 'invalid_json')
  assert.doesNotMatch(errors[0].message, /not-json/)

  const oversized = new JsonLineDecoder({ onRecord() {}, onError: (error) => errors.push(error) })
  oversized.push(Buffer.alloc(MAX_PROTOCOL_LINE_BYTES + 1, 0x61))
  assert.equal(errors[1].code, 'line_too_large')

  const truncated = new JsonLineDecoder({ onRecord() {}, onError: (error) => errors.push(error) })
  truncated.push(Buffer.from('{"protocol":1}'))
  truncated.end()
  assert.equal(errors[2].code, 'truncated_line')
})

test('inspection record is strict, absolute-path-only, and contains no secret fields', () => {
  assert.deepEqual(validateInspectRecord(inspection), inspection)
  assert.throws(
    () => validateInspectRecord({ ...inspection, api_key: 'secret' }),
    (error) => error instanceof ProtocolError && error.code === 'unexpected_field',
  )
  assert.throws(
    () => validateInspectRecord({ ...inspection, data_dir: 'relative-data' }),
    (error) => error instanceof ProtocolError && error.code === 'invalid_inspect',
  )
  assert.throws(
    () => validateInspectRecord({ ...inspection, origin: 'http://localhost:8791' }),
    (error) => error instanceof ProtocolError && error.code === 'invalid_inspect',
  )
  assert.throws(
    () => validateInspectRecord({ ...inspection, config_exists: false }),
    (error) => error instanceof ProtocolError && error.code === 'config_missing',
  )
  assert.throws(
    () => validateInspectRecord({ ...inspection, config_valid: false }),
    (error) => error instanceof ProtocolError && error.code === 'config_invalid',
  )
  assert.throws(
    () => validateInspectRecord({ ...inspection, config_path: 'D:\\temp\\trip\\other.env' }, {
      expectedConfigPath: inspection.config_path,
    }),
    (error) => error instanceof ProtocolError && error.code === 'config_path_mismatch',
  )
  assert.throws(
    () => validateInspectRecord({ ...inspection, host: '::1', origin: 'http://[::1]:8791' }),
    (error) => error instanceof ProtocolError && error.code === 'invalid_inspect',
  )
  assert.throws(
    () => validateInspectRecord({ ...inspection, config_valid: false, host: '::1', origin: '' }),
    (error) => error instanceof ProtocolError && error.code === 'config_invalid',
  )
})

test('packaged inspect errors accept only the fixed four-field config failure contract', () => {
  const inspectError = {
    protocol: 1,
    type: 'inspect_error',
    stage: 'config',
    code: 'database_missing',
  }
  assert.equal(INSPECT_ERROR_CODES.size, 14)
  assert.deepEqual(validateInspectErrorRecord(inspectError), inspectError)
  assert.throws(
    () => validateInspectErrorRecord({ ...inspectError, path: 'D:\\private\\config.env' }),
    (error) => error instanceof ProtocolError && error.code === 'invalid_inspect_error',
  )
  assert.throws(
    () => validateInspectErrorRecord({ ...inspectError, stage: 'paths' }),
    (error) => error instanceof ProtocolError && error.code === 'invalid_inspect_error',
  )
  assert.throws(
    () => validateInspectErrorRecord({ ...inspectError, code: 'arbitrary_failure' }),
    (error) => error instanceof ProtocolError && error.code === 'invalid_inspect_error',
  )
})

test('child events must match nonce, spawned PID, expected listen address, and lifecycle order', () => {
  const expected = { host: '127.0.0.1', port: 8791, origin: 'http://127.0.0.1:8791' }
  const identity = { nonce: 'ab'.repeat(16), pid: 4312, expected }
  const starting = {
    protocol: 1,
    type: 'starting',
    nonce: identity.nonce,
    pid: identity.pid,
  }
  const ready = {
    protocol: 1,
    type: 'ready',
    nonce: identity.nonce,
    pid: identity.pid,
    ...expected,
  }
  assert.deepEqual(validateChildRecord(starting, identity, { started: false }), starting)
  assert.deepEqual(validateChildRecord(ready, identity, { started: true }), ready)
  assert.throws(
    () => validateChildRecord({ ...ready, nonce: 'cd'.repeat(16) }, identity, { started: true }),
    (error) => error instanceof ProtocolError && error.code === 'identity_mismatch',
  )
  assert.throws(
    () => validateChildRecord({ ...ready, pid: 4313 }, identity, { started: true }),
    (error) => error instanceof ProtocolError && error.code === 'identity_mismatch',
  )
  assert.throws(
    () => validateChildRecord({ ...ready, origin: 'http://127.0.0.1:8000' }, identity, { started: true }),
    (error) => error instanceof ProtocolError && error.code === 'ready_mismatch',
  )
  assert.throws(
    () => validateChildRecord(ready, identity, { started: false }),
    (error) => error instanceof ProtocolError && error.code === 'invalid_transition',
  )
})

test('error protocol exposes only allowlisted stage and machine code', () => {
  const identity = { nonce: '12'.repeat(16), pid: 55, expected: inspection }
  const errorRecord = {
    protocol: 1,
    type: 'error',
    nonce: identity.nonce,
    pid: identity.pid,
    stage: 'bind',
    code: 'address_in_use',
  }
  assert.deepEqual(validateChildRecord(errorRecord, identity, { started: true }), errorRecord)
  assert.throws(
    () => validateChildRecord({ ...errorRecord, stack: 'private path' }, identity, { started: true }),
    (error) => error instanceof ProtocolError && error.code === 'unexpected_field',
  )
})
