const test = require('node:test')
const assert = require('node:assert/strict')

const { parseQaFixtureResult, requireQaPythonSuccess, runQaPythonProcess } = require('../scripts/qa-python-runner')

test('QA fixture process preserves only fixed error DTOs from a nonzero child exit', () => {
  const processResult = runQaPythonProcess('python.exe', ['fixture.py'], {
    cwd: process.cwd(),
    env: {},
    spawnSync: (_executable, _args, options) => {
      assert.equal(options.encoding, 'utf8')
      assert.deepEqual(options.stdio, ['ignore', 'pipe', 'pipe'])
      return {
        status: 1,
        stdout: '{"ok":false,"code":"qa_fixture_has_active_jobs"}\n',
        stderr: 'private traceback detail is not retained',
      }
    },
  })

  assert.deepEqual(processResult, {
    status: 1,
    signal: null,
    stdout: '{"ok":false,"code":"qa_fixture_has_active_jobs"}',
  })
  assert.throws(() => parseQaFixtureResult(processResult), { code: 'qa_fixture_has_active_jobs' })
  assert.throws(() => requireQaPythonSuccess(processResult), { code: 'qa_python_exit_1' })
})

test('QA fixture process rejects unknown error codes and malformed child output safely', () => {
  const unknown = { status: 1, signal: null, stdout: '{"ok":false,"code":"D:\\\\private\\\\secret"}' }
  assert.throws(() => parseQaFixtureResult(unknown), { code: 'qa_fixture_failed' })
  assert.throws(
    () => parseQaFixtureResult({ status: 0, signal: null, stdout: 'not-json' }),
    { code: 'qa_fixture_output_invalid' },
  )
  assert.throws(
    () => parseQaFixtureResult({ status: 1, signal: 'SIGTERM', stdout: '' }),
    { code: 'qa_python_terminated' },
  )
})
