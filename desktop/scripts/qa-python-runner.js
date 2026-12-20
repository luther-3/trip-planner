const childProcess = require('node:child_process')

const QA_FIXTURE_ERROR_CODES = Object.freeze(new Set([
  'data_dir_must_be_absolute',
  'data_dir_missing',
  'database_missing',
  'server_identity_missing',
  'database_integrity_failed',
  'qa_fixture_failed',
  'qa_fixture_has_active_jobs',
  'qa_fixture_image_missing',
  'qa_fixture_image_path_invalid',
  'qa_fixture_image_hash_mismatch',
  'qa_fixture_job_cancel_failed',
  'qa_fixture_job_state_invalid',
  'qa_fixture_trip_missing',
  'qa_fixture_text_missing',
]))

function makeQaPythonError(code) {
  return Object.assign(new Error(code), { code })
}

function processStatusCode(status) {
  return Number.isInteger(status) && status >= 0 && status <= 255
    ? `qa_python_exit_${status}`
    : 'qa_python_exit_unknown'
}

function runQaPythonProcess(executable, args, {
  cwd,
  env,
  timeout = 60000,
  spawnSync = childProcess.spawnSync,
} = {}) {
  let result
  try {
    result = spawnSync(executable, args, {
      cwd,
      env,
      encoding: 'utf8',
      windowsHide: true,
      timeout,
      stdio: ['ignore', 'pipe', 'pipe'],
    })
  } catch {
    throw makeQaPythonError('qa_python_spawn_failed')
  }
  if (result?.error) {
    throw makeQaPythonError(result.error.code === 'ETIMEDOUT' ? 'qa_python_timeout' : 'qa_python_spawn_failed')
  }
  const stdout = typeof result?.stdout === 'string'
    ? result.stdout.trim()
    : Buffer.isBuffer(result?.stdout) ? result.stdout.toString('utf8').trim() : ''
  return Object.freeze({
    status: Number.isInteger(result?.status) ? result.status : null,
    signal: typeof result?.signal === 'string' ? result.signal : null,
    stdout,
  })
}

function requireQaPythonSuccess(result) {
  if (result.status === 0) return result
  if (result.signal) throw makeQaPythonError('qa_python_terminated')
  throw makeQaPythonError(processStatusCode(result.status))
}

function parseQaFixtureResult(processResult) {
  if (processResult.signal) throw makeQaPythonError('qa_python_terminated')
  let result
  try {
    result = JSON.parse(processResult.stdout)
  } catch {
    if (processResult.status !== 0) throw makeQaPythonError(processStatusCode(processResult.status))
    throw makeQaPythonError('qa_fixture_output_invalid')
  }
  if (!result || typeof result !== 'object' || Array.isArray(result)) {
    throw makeQaPythonError('qa_fixture_output_invalid')
  }
  if (result.ok !== true) {
    const code = typeof result.code === 'string' && QA_FIXTURE_ERROR_CODES.has(result.code)
      ? result.code
      : 'qa_fixture_failed'
    throw makeQaPythonError(code)
  }
  if (processResult.status !== 0) throw makeQaPythonError(processStatusCode(processResult.status))
  return result
}

module.exports = {
  parseQaFixtureResult,
  requireQaPythonSuccess,
  runQaPythonProcess,
}
